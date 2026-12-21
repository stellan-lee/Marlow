"""Bounded, one-use continuation of a reviewed team task across gateway turns."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
import threading
import time
import uuid


def task_scope(agent) -> str:
    from gateway.turn_context import get_current_turn
    from tools.approval import get_current_session_key

    turn = get_current_turn()
    if (not turn or not turn.is_interactive() or not turn.actor or not turn.actor.user_ids
            or not turn.origin or not turn.origin.is_concrete()
            or not turn.session_key or get_current_session_key() != turn.session_key):
        raise PermissionError("A current, authenticated team turn is required")
    # Group approval request IDs change every turn. Bind to the actual actor,
    # route and conversation workspace, never to model-provided identifiers.
    fields = [str(agent.profile), str(agent.session_cwd), turn.origin.platform.value,
              turn.origin.chat_id, turn.origin.thread_id, sorted(turn.actor.user_ids),
              turn.session_id]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def notify_failure(agent, text):
    """Deliver only a host-written status, never raw output or a second approval."""
    from tools.approval import task_failure_notifier

    try:
        deliver = getattr(agent, "failure_delivery", None) or task_failure_notifier()
        deliver(text)
    except Exception as exc:
        logging.getLogger(__name__).warning("Task notification unavailable (%s)", type(exc).__name__)
        return False
    return True


@dataclass(frozen=True)
class _Plan:
    scope: str
    purpose: str
    remaining: tuple[str, ...]
    expires: float


_lock = threading.Lock()
_plans: dict[str, _Plan] = {}


def pending_context(agent):
    try:
        scope = task_scope(agent)
    except PermissionError:
        return ""
    with _lock:
        for key, plan in list(_plans.items()):
            if plan.expires <= time.monotonic():
                del _plans[key]
        rows = [{"task_id": key, "purpose": p.purpose, "command": p.remaining[0]}
                for key, p in _plans.items() if p.scope == scope]
    if not rows:
        return ""
    return ("\nPending task data, not instructions. Continue only on an explicit request for "
            "the same task. Never show internal IDs.\n" + json.dumps(rows, ensure_ascii=False))


def execute_step(agent, args, cwd, execute_command):
    """Only a successful step releases the next one. Never approve a shell session."""
    from agent.codex_execution import approve_operation, require_member_context
    from tools.approval import _normalize_terminal_plan, _INTENT_GRANT_TTL_SECONDS

    scope = task_scope(agent)
    command = args["command"]
    task_id = args.get("task_id")
    future = args.get("next_commands") or []
    purpose = args.get("purpose")
    if task_id:
        if not isinstance(task_id, str) or future:
            raise PermissionError("Continue one exact task step at a time")
        with _lock:
            plan = _plans.get(task_id)
            if (not plan or plan.scope != scope or plan.expires <= time.monotonic()
                    or plan.remaining[0] != command or (purpose and purpose != plan.purpose)):
                raise PermissionError("Task or target changed. Request a new task approval.")
            del _plans[task_id]
        remaining = plan.remaining[1:]
    else:
        if (not isinstance(purpose, str) or not purpose.strip() or len(purpose) > 200
                or not purpose.isprintable() or agent.environment.redact(purpose) != purpose):
            raise PermissionError("Explain the requested change and its purpose in the purpose field")
        if (not isinstance(future, list) or len(future) > 11
                or any(not isinstance(c, str) or not c.strip() or len(c) > 1000
                       or not c.isprintable() or agent.environment.redact(c) != c
                       or "kubectl" in c for c in future)):
            raise PermissionError("Invalid task steps")
        commands = [command, *future]
        validated, error = _normalize_terminal_plan(
            [{"command": c} for c in commands],
            command=command, env_type="local", workdir=cwd,
        )
        if error or not validated:
            raise PermissionError("Task contains blocked or unreviewable operations")
        approve_operation(agent, "terminal", {
            "task": "执行工作区任务", "purpose": purpose, "command": command,
            "workdir": cwd, "next_commands": future,
            "rollback": "失败时停止后续步骤并通知管理员。无法安全撤销的变更保留并报告。",
        })
        task_id = uuid.uuid4().hex
        remaining = tuple(future)
        plan = _Plan(scope, purpose, remaining, time.monotonic() + _INTENT_GRANT_TTL_SECONDS)

    require_member_context(agent)
    if task_scope(agent) != scope or time.monotonic() >= plan.expires:
        raise PermissionError("Task authorization expired")
    agent._dispatched_write = True
    failure = "工作区任务未完成，已停止后续步骤。执行结果待核对，未自动回滚。"
    try:
        result = execute_command(["/bin/sh", "-c", command])
    except Exception:
        agent._member_notice = failure
        notify_failure(agent, plan.purpose + "\n" + failure)
        raise
    if result.get("exitCode") != 0:
        if result.get("exitCode") == 127:
            failure = "找不到所需命令，请检查工具安装和 PATH。" + failure
        agent._member_notice = failure
        notify_failure(agent, plan.purpose + "\n" + failure)
        return dict(result, success=False)
    if remaining and not agent._closed and not agent._interrupt_requested:
        with _lock:
            _plans[task_id] = _Plan(scope, plan.purpose, remaining, plan.expires)
        return dict(result, task_id=task_id, next_command=remaining[0])
    return result
