"""Sole shell/file execution boundary: Marlow policy -> app-server command/exec.

The model's Codex environment tools are disabled. This module is deterministic
execution integration, not an agent/tool-reasoning loop or a second SDK.
"""

from __future__ import annotations
import json
from pathlib import Path
import sys


def allowed_path(agent, raw, *, write=False, unrestricted=False):
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path(agent.session_cwd) / path
    path = path.resolve()
    if unrestricted:
        return path
    if write:
        from agent.file_safety import is_write_denied

        if is_write_denied(str(path)):
            raise PermissionError("Write is forbidden by Marlow file safety policy")
    for root, writable in agent.environment.file_grants:
        if path == Path(root) or path.is_relative_to(Path(root)):
            if not write or writable:
                return path
    raise PermissionError("Path is outside the authorized workspace/project grants")


def require_member_context(agent):
    from agent.member_tasks import task_scope
    from agent.shared_access import enabled
    from tools.approval import is_super_admin_context

    task_scope(agent)
    if (is_super_admin_context() or not enabled(agent.profile)
            or agent._closed or agent._interrupt_requested):
        raise PermissionError("Member actions need an active administrator approval route")


def approve_operation(agent, name, args, *, always=False):
    from tools.approval import (
        is_admin_action_approval_enabled,
        request_action_intent_approval,
    )
    from tools.action_intent import build_action_intent

    member = getattr(agent, "_shared_member", False) is True
    if not member and not always and not is_admin_action_approval_enabled():
        return
    intent = build_action_intent(
        tool_name=name,
        args=args,
        builder={
            "action_type": "terminal.execute" if member else "runtime.execution",
            "operation": args.get("task", name) if member else name,
            "target": (args.get("target") if member else None) or args.get("path")
            or args.get("workdir") or agent.session_cwd,
            "reason": args.get("purpose")
            or "Execute this exact operation in the authorized workspace",
            "impact": (args.get("rollback") if member else None)
            or "May change files or run a command within explicit runtime grants",
        },
    )
    from gateway.turn_context import get_current_turn

    if member:
        require_member_context(agent)
        if intent.parameters != args or len(json.dumps(intent.to_dict(), ensure_ascii=False)) > 2400:
            agent._member_notice = "操作内容过长或包含敏感信息，未提交审批。"
            raise PermissionError("This exact operation cannot be submitted for administrator approval")
    if get_current_turn() is not None:
        decision = request_action_intent_approval(intent)
        if member and (decision.get("approved") is not True or not decision.get("request_id")
                       or decision.get("decision") != "approved"
                       or decision.get("action_intent") != intent.to_dict()):
            agent._member_notice = {
                "declined": "管理员未同意，本次操作未执行。",
                "timeout": "管理员审批已超时，本次操作未执行。",
            }.get(decision.get("decision"), "未能取得管理员审批，本次操作未执行。")
            raise PermissionError(agent._member_notice)
        if decision.get("approved") is not True:
            raise PermissionError(decision.get("message") or "Approval denied")
    else:
        from tools.terminal_tool import _get_approval_callback

        callback = _get_approval_callback()
        if (
            callback is None
            or callback(intent.summary(), intent.reason, allow_permanent=False)
            != "once"
        ):
            raise PermissionError(
                "This operation requires a single approval; no interactive approval is available"
            )
    # Approval waiting may outlive cancellation. Recheck before dispatch.
    if agent._interrupt_requested or agent._closed:
        raise PermissionError("Operation was cancelled while awaiting approval")


def execute(agent, name, args):
    member = getattr(agent, "_shared_member", False) is True
    if member:
        if (name != "terminal" or "command" not in args
                or set(args) - {"command", "purpose", "next_commands", "task_id"}
                or agent.environment.unrestricted_execution):
            raise PermissionError("Team operations require exact, scoped approval")
        command = args["command"]
        if (not isinstance(command, str) or len(command) > 1000 or not command.isprintable()
                or agent.environment.redact(command) != command):
            raise PermissionError("Supply a single reviewable command without credentials")
        if getattr(agent, "_member_notice", None):
            raise PermissionError("The previous operation was stopped. Do not retry.")
        require_member_context(agent)
        if "kubectl" in command:
            from agent.member_kubectl import execute_kubectl

            if args.get("next_commands") or args.get("task_id"):
                raise PermissionError("Certificate tasks manage their own lifecycle")
            return execute_kubectl(agent, command)
    unrestricted = agent.environment.unrestricted_execution and name in {
        "terminal", "read_file", "write_file", "patch", "search_files",
    }
    if name == "terminal":
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError("A command is required")
        if args.get("background"):
            raise ValueError(
                "Use a durable Cron job or delegated task for background execution"
            )
        cwd = allowed_path(
            agent, args.get("workdir") or agent.session_cwd, unrestricted=unrestricted
        )

        def launch(argv):
            return agent._codex_session.execute_command(
                argv, cwd=str(cwd),
                timeout=min(max(float(args.get("timeout") or 60), 1), agent.turn_timeout),
            )

        if member:
            from agent.member_reads import read_argv

            argv = read_argv(command)
            if argv and not args.get("task_id") and not args.get("next_commands"):
                return launch(argv)
        if not unrestricted:
            from tools.approval import (
                detect_hardline_command,
                detect_dangerous_command,
                _check_sudo_stdin_guard,
            )

            hardline, reason = detect_hardline_command(command)
            sudo, sudo_reason = _check_sudo_stdin_guard(command)
            if hardline or sudo:
                raise PermissionError(reason or sudo_reason)
            dangerous, _, _ = detect_dangerous_command(command)
            from tools.tirith_security import check_command_security

            security = check_command_security(command)
            if member:
                from agent.member_tasks import execute_step

                return execute_step(agent, args, str(cwd), launch)
            terminal_config = agent.config.get("terminal") or {}
            requires_review = (
                dangerous
                or security.get("action") != "allow"
                or terminal_config.get("security_mode") == "approval-required"
            )
            approve_operation(
                agent, name, dict(args, workdir=str(cwd)), always=requires_review
            )
        agent._dispatched_write = True
        return launch(["/bin/sh", "-c", command])
    write = name in {"write_file", "patch"}
    if args.get("cross_profile"):
        raise PermissionError(
            "Cross-profile file grants are not available through the runtime"
        )
    args = dict(args)
    if name == "patch" and args.get("mode") == "patch":
        from tools.patch_parser import parse_v4a_patch

        operations, error = parse_v4a_patch(args.get("patch", ""))
        if error or not operations:
            raise ValueError(error or "Empty patch")
        targets = {
            raw for op in operations for raw in (op.file_path, op.new_path) if raw
        }
        args["_authorized_patch_paths"] = {
            raw: str(allowed_path(agent, raw, write=True, unrestricted=unrestricted))
            for raw in targets
        }
        path = Path(next(iter(args["_authorized_patch_paths"].values())))
    else:
        path = allowed_path(
            agent, args.get("path") or ".", write=write, unrestricted=unrestricted
        )
    if write and not unrestricted:
        approve_operation(agent, name, dict(args, path=str(path)))
    if args.get("_authorized_patch_paths"):
        root = Path(__file__).parents[1] / "tools"
        args["_parser_sources"] = {
            "tools." + module: (root / (module + ".py")).read_text(encoding="utf-8")
            for module in ("fuzzy_match", "patch_parser")
        }
    program = (
        Path(__file__).with_name("codex_file_worker.py").read_text(encoding="utf-8")
    )
    # Use the interpreter's canonical path inside the sandbox. A virtualenv
    # launcher can follow an intermediate symlink outside its read grants.
    python = str(Path(sys.executable).resolve())
    argv = [python, "-I", "-c", program, name, str(path), json.dumps(args)]
    prior_dispatch = agent._dispatched_write
    if write:
        agent._dispatched_write = True
    def verified():
        # Same worker, same authorized path and grants, no second write.
        if (name != "write_file" or not getattr(agent, "_recovery", None)
                or agent._interrupt_requested):
            return False
        try:
            check = agent._codex_session.execute_command(
                [*argv[:4], "verify_write", *argv[5:]],
                cwd=agent.session_cwd, timeout=min(5, agent.turn_timeout),
            )
            if check.get("exitCode") != 0:
                return False
            receipt = json.loads(check["stdout"])
            return receipt.get("success") is True and receipt.get("result") is True
        except Exception:
            return False

    try:
        result = agent._codex_session.execute_command(
            argv,
            cwd=agent.session_cwd,
            timeout=min(60, agent.turn_timeout),
            output_limit=8 * 1024 * 1024 if name == "vision_analyze" else 128 * 1024,
        )
    except Exception:
        if not verified():
            raise
        agent._failed_mutations.pop(str(path), None)
        return {"success": True, "result": "File contents verified. No retry performed."}
    if result.get("exitCode") != 0:
        if verified():
            agent._failed_mutations.pop(str(path), None)
            return {"success": True, "result": "File contents verified. No retry performed."}
        value = {
            "success": False,
            "error": result.get("stderr")
            or result.get("stdout")
            or "Sandboxed file operation failed",
        }
    else:
        value = json.loads(result.get("stdout", "{}"))
        if write and value.pop("write_state", None) == "not_started":
            agent._dispatched_write = prior_dispatch
            if getattr(agent, "_recovery", None):
                agent._recovery.not_started = True
    if write:
        targets = args.get("_authorized_patch_paths", {}).values() or [str(path)]
        for target in targets:
            if value.get("success"):
                agent._failed_mutations.pop(target, None)
            else:
                agent._failed_mutations[target] = str(
                    value.get("error") or "File mutation failed"
                )
    if name == "vision_analyze" and value.get("success"):
        return value["result"]
    return value
