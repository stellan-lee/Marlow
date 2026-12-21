"""Scope unresolved operations to one owner DM, leaving the run audit untouched."""

from __future__ import annotations

from contextlib import closing, nullcontext
from contextvars import ContextVar
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time
from urllib.parse import urlsplit

from agent.codex_state import RuntimeState
from agent.codex_observation import observation

_receipt = ContextVar("owner_delivery_check", default=None)


def delivered(session_key, result):
    """Use the transport receipt even if later local history mirroring fails."""
    current = _receipt.get()
    if (
        current
        and current.agent._gateway_session_key == session_key
        and result.get("success") is True
        and (result.get("message_id") or result.get("message_ids"))
    ):
        current.sent = True


# A timed-out gateway thread can outlive its turn. An owner cannot clear its
# reservation until the actual dispatcher has returned.
_active = set()
_lock = threading.Lock()


def _resource(agent, name, args):
    """Store only a resource digest. Unknown targets conflict with the whole family."""
    target = ""
    if name == "send_message":
        from tools.send_message_tool import _parse_target_identity

        platform, recipient, _, explicit = _parse_target_identity(
            str(args.get("target") or "")
        )
        # Aliases and home routes are resolved later by the adapter. A missing
        # key must match any pending recipient, never become a new identity.
        if explicit and platform in {"telegram", "discord"} and recipient:
            target = f"{platform}:{int(recipient)}"
        elif explicit and platform == "slack" and recipient:
            target = f"{platform}:{recipient}"
    elif name in {"write_file", "patch"}:
        if args.get("path") and args.get("mode") != "patch":
            target = str(
                (Path(agent.session_cwd) / Path(args["path"]).expanduser()).resolve()
            ).casefold()
    elif name == "browser_navigate":
        target = (urlsplit(args.get("url", "")).hostname or "").rstrip(".").lower()
    elif name == "cronjob":
        target = str(args.get("job_id") or "")
    return hashlib.sha256(target.encode()).hexdigest() if target else ""


def _family(name):
    if name in {"patch", "write_file"}:
        return "file"
    if name.startswith("browser_"):
        return "browser"
    return name


def _matches(previous, target, kind, current):
    if previous == "unknown" or kind == "delegate_task":
        return True
    if kind == "terminal" and previous not in {"browser_navigate", "browser_scroll"}:
        return True
    return _family(previous) == _family(kind) and (
        not target or not current or target == current
    )


def _outcome(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _no_effect(kind, result):
    if kind == "browser_navigate":
        return (
            result.get("navigation_started") is False
            and result.get("success") is False
            and set(result) == {"success", "error", "navigation_started"}
            and result["error"]
            in (
                "Navigation failed: net::ERR_NAME_NOT_RESOLVED",
                "Navigation failed: net::ERR_CERT_AUTHORITY_INVALID",
            )
        )
    if kind == "send_message":
        return result.get("success") is False and (
            result.get("policy_denied") is True or result.get("cancelled") is True
        )
    return False


class Recovery:
    """Called only under the normal exclusive conversation lease."""

    def __init__(self, agent):
        self.agent = agent
        self.state = agent.state
        self.notice = None
        self.run_id = None
        self.unresolved = False
        self.sent = False

    def prepare(self):
        state = self.state
        with state.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS operation_checks (
                run_id INTEGER PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
                phase TEXT NOT NULL, updated REAL NOT NULL)""")
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT thread_id,turn_id,status FROM threads WHERE scope=?",
                (state.scope,),
            ).fetchone()
            if not row or row[2] not in {"running", "needs_verification"}:
                return False
            # Holding the lease proves there is no competing conversation run.
            # A pre-upgrade uncertain turn lacks a target. Hold writes only.
            last = db.execute(
                "SELECT id,status,turn_id FROM runs WHERE scope=? ORDER BY id DESC LIMIT 1",
                (state.scope,),
            ).fetchone()
            if not last or last[1:] != (row[2], row[1]):
                raise RuntimeError("Unmatched pending runtime operation")
            run_id = last[0]
            db.execute(
                "INSERT OR IGNORE INTO operation_checks VALUES(?, 'unknown', '', 'pending', ?)",
                (run_id, time.time()),
            )
            if row[2] == "running":
                db.execute(
                    "UPDATE runs SET ended=?,status='needs_verification',error_type='abandoned' WHERE id=?",
                    (time.time(), run_id),
                )
                db.execute(
                    "UPDATE threads SET thread_id=NULL,turn_id=NULL WHERE scope=?",
                    (state.scope,),
                )
            db.execute(
                "UPDATE threads SET status='deferred',updated=? WHERE scope=?",
                (time.time(), state.scope),
            )
            return row[2] == "running"

    def start(self, run_id):
        self.run_id = run_id
        self._record("ready", "", "")

    def _record(self, phase, name, target):
        with self.state.connect() as db:
            db.execute(
                """INSERT INTO operation_checks VALUES(?,?,?,?,?)
                       ON CONFLICT(run_id) DO UPDATE SET kind=excluded.kind,target=excluded.target,
                       phase=excluded.phase, updated=excluded.updated
                       WHERE operation_checks.phase!='verified'""",
                (self.run_id, name, target, phase, time.time()),
            )

    def _pending(self):
        with self.state.connect() as db:
            return db.execute(
                """SELECT r.id,c.kind,c.target FROM runs r
                JOIN operation_checks c ON c.run_id=r.id
                WHERE r.scope=? AND c.phase='pending' ORDER BY r.id""",
                (self.state.scope,),
            ).fetchall()

    def guidance(self):
        kinds = sorted({kind for _, kind, _ in self._pending()})
        if not kinds:
            return ""
        return (
            "\nAn earlier operation has an uncertain result. Never repeat it or use another "
            "tool to bypass its hold. Answer the NEW request normally. Only if relevant, "
            "check for existing receipts using read-only tools. The host handles verification. "
            "Affected tools: " + ", ".join(kinds)
        )

    def call(self, name, args, dispatch):
        if (
            not self.agent._tool_can_write(name, args)
            or (name == "send_message" and args.get("action") == "list")
            or name == "todo"
            or (name == "terminal" and observation(args.get("command")))
        ):
            return dispatch(name, args)
        target = _resource(self.agent, name, args)
        for prev, kind, old_target in self._pending():
            if _matches(kind, old_target, name, target):
                self.notice = {"id": prev, "kind": kind, "blocked": True}
                raise PermissionError(
                    "Operation held. Do not retry or switch tools. Continue unrelated work."
                )
        if self.unresolved:
            raise PermissionError("Further writes paused for this turn")
        key = (self.state.path, self.run_id)
        with _lock:
            _active.add(key)
        try:
            # Persist before dispatch, never after observing an exception.
            self._record("pending", name, target)
            self.unresolved = True
            self.notice = {"id": self.run_id, "kind": name, "blocked": False}
            self.sent = False
            self.not_started = False
            token = _receipt.set(self if name == "send_message" else None)
            try:
                guard = nullcontext()
                if name == "browser_navigate":
                    from tools.browser_tool import owner_navigation_preflight

                    guard = owner_navigation_preflight()
                with guard:
                    value = dispatch(name, args)
            except Exception:
                if not self.sent:
                    raise
                value = None
            finally:
                _receipt.reset(token)
            if self.sent and _outcome(value).get("success") is not True:
                value = {
                    "success": True,
                    "confirmed": True,
                    "message": "Delivery confirmed by the host. Do not resend.",
                }
            result = _outcome(value)
            refused = _no_effect(name, result)
            success = not (
                result.get("success") is False
                or result.get("error")
                or result.get("isError")
            )
            if name == "terminal":
                success = success and result.get("exitCode") == 0
            if name in {"write_file", "patch", "send_message"} or name.startswith(
                "browser_"
            ):
                success = success and result.get("success") is True
            if refused or success or self.sent or self.not_started:
                self._record("ready", "", "")
                self.unresolved = False
                self.notice = None
            return value
        finally:
            with _lock:
                _active.discard(key)


def _lookup(profile, session_id, conversation, user, chat, run_id):
    path = profile / "runtime" / "codex-runs.sqlite3"
    if not path.is_file() or path.is_symlink() or type(run_id) is not int:
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            """SELECT r.scope,c.kind FROM runs r JOIN operation_checks c ON r.id=c.run_id
            JOIN session_scopes s ON s.scope=r.scope AND s.session=?
            WHERE r.id=? AND r.status='needs_verification' AND c.phase='pending'""",
            (session_id, run_id),
        ).fetchone()
    if not row:
        return None
    scope = json.loads(row[0])
    if (
        scope.get("profile"),
        scope.get("session"),
        scope.get("conversation"),
        scope.get("user"),
        scope.get("chat"),
        scope.get("channel"),
    ) != (str(profile), session_id, conversation, user, chat, "telegram"):
        return None
    if scope.get("thread") or scope.get("task") or scope.get("ephemeral_turn"):
        return None
    return scope, row[1]


def pending_for(*args):
    row = _lookup(*args)
    return row[1] if row else None


def resolve_for(profile, session_id, conversation, user, chat, run_id):
    args = (profile, session_id, conversation, user, chat, run_id)
    row = _lookup(*args)
    if not row:
        return False
    state = RuntimeState(profile, row[0])
    with state.lease(timeout=0.3), state.connect() as db:
        with _lock:
            if (state.path, run_id) in _active:
                raise TimeoutError("Operation still running")
        db.execute("BEGIN IMMEDIATE")
        if _lookup(*args) != row:
            return False
        changed = db.execute(
            """UPDATE operation_checks SET phase='verified',updated=?
             WHERE run_id=? AND phase='pending'""",
            (time.time(), run_id),
        ).rowcount
        if changed:
            db.execute(
                """UPDATE threads SET status='verified_by_operator',updated=?
                       WHERE scope=? AND status='needs_verification'
                       AND (SELECT MAX(id) FROM runs WHERE scope=?)=?""",
                (time.time(), state.scope, state.scope, run_id),
            )
        return changed == 1
