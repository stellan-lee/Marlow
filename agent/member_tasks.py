"""Authenticated team task scope and execution failure handling."""
from __future__ import annotations

import hashlib
import json
import logging


def task_scope(agent) -> str:
    from gateway.turn_context import get_current_turn
    from tools.approval import get_current_session_key

    turn = get_current_turn()
    if (not turn or not turn.is_interactive() or not turn.actor or not turn.actor.user_ids
            or not turn.origin or not turn.origin.is_concrete()
            or not turn.session_key or get_current_session_key() != turn.session_key):
        raise PermissionError("A current, authenticated team turn is required")
    # Session keys can change between turns. Bind to the actual actor,
    # route and conversation workspace, never to model-provided identifiers.
    fields = [str(agent.profile), str(agent.session_cwd), turn.origin.platform.value,
              turn.origin.chat_id, turn.origin.thread_id, sorted(turn.actor.user_ids),
              turn.session_id]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def notify_failure(agent, text):
    """Deliver only a host-written status, never raw output."""
    from tools.approval import task_failure_notifier

    try:
        deliver = getattr(agent, "failure_delivery", None) or task_failure_notifier()
        deliver(text)
    except Exception as exc:
        logging.getLogger(__name__).warning("Task notification unavailable (%s)", type(exc).__name__)
        return False
    return True


def execute_command(agent, command, launch):
    """Treat any shell command as a possible write, even after a failed exit."""
    from agent.codex_execution import require_member_context

    require_member_context(agent)
    agent._dispatched_write = True
    failure = "工作区命令未完成，已停止后续步骤。执行结果待核对，未自动回滚。"
    try:
        result = launch(["/bin/sh", "-c", command])
    except Exception:
        agent._member_notice = failure
        notify_failure(agent, failure)
        raise
    if result.get("exitCode") != 0:
        if result.get("exitCode") == 127:
            failure = "找不到所需命令，请检查工具安装和 PATH。" + failure
        agent._member_notice = failure
        notify_failure(agent, failure)
        return dict(result, success=False)
    return result
