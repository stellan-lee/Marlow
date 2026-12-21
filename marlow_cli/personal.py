"""Owner controls shared by the local CLI and explicitly bound private chats."""

import json
import re

from agent import personal_docs, personal_memory
from marlow_constants import get_marlow_home

_ACTIONS = {"complete", "ignore", "track", "snooze"}
_COMMANDS = ("notes", "forget", "inbox", "okr", "complete", "snooze", "ignore", "track")
_USAGE = "/personal notes | forget ID | inbox | okr | complete ID | snooze ID YYYY-MM-DD | ignore ID | track ID"


def _writable(config):
    mode = (config.get("memory") or {}).get("memory_write_mode")
    return str(mode or "").strip().lower() not in {"off", "none", "read-only"}


def _perform(config, command, args, *, local=False):
    opts = personal_memory.settings(config)
    if not opts:
        raise PermissionError("未开启个人助理。")
    root = get_marlow_home()
    if command not in _COMMANDS and not (local and command == "sync"):
        raise ValueError(_USAGE)
    n_args = (
        2 if command == "snooze" else int(command in _ACTIONS or command == "forget")
    )
    if len(args) != n_args:
        raise ValueError(_USAGE)
    if command in _ACTIONS | {"sync", "forget"} and not _writable(config):
        raise PermissionError("当前记忆为只读。")
    if command in {"notes", "forget"}:
        notes = [
            n
            for n in personal_memory.list_notes(root)
            if (local or n["project"] in ("", "default"))
            and personal_memory._safe(n["text"])
        ]
        if command == "notes":
            return [{"id": n["id"], "text": n["text"]} for n in notes]
        if not any(n["id"] == args[0] for n in notes):
            raise ValueError("找不到这条记忆。")
        personal_memory.forget_note(root, args[0])
        if opts.get("twin_enabled") is True:
            from agent.personal_twin import refresh

            refresh(root)
        return {"action": "forget", "id": args[0]}
    if opts.get("feishu_enabled") is not True:
        raise PermissionError("未开启飞书文档同步。")
    lark_profile = opts.get("lark_profile", "")
    if command == "okr":
        if opts.get("okr_enabled") is not True:
            raise PermissionError("未开启飞书 OKR 同步。")
        from agent.personal_okr import summary

        return summary(root, lark_profile=lark_profile)
    if command == "sync":
        from marlow_cli.config import read_raw_config

        def authorized():
            current = read_raw_config()
            active = personal_memory.settings(current)
            return (
                get_marlow_home() == root
                and _writable(current)
                and active.get("feishu_enabled") is True
                and active.get("lark_profile", "") == lark_profile
            )

        report = personal_docs.sync_daily(
            root, force=True, lark_profile=lark_profile, authorized=authorized
        )
        if opts.get("twin_enabled") is True and report["status"] != "busy":
            from agent.personal_twin import refresh

            refresh(root)
        return report
    rows = personal_docs.inbox(
        root, lark_profile=lark_profile, suppressed=personal_memory.suppressed(root)
    )
    if command == "inbox":
        return rows
    if not any(row["id"] == args[0] for row in rows):
        raise ValueError("找不到该跟进事项。")
    return personal_docs.update_followup(
        root,
        args[0],
        command,
        lark_profile=lark_profile,
        until=args[1] if command == "snooze" else "",
    )


def register(subparsers):
    for name, help_text in (
        ("notes", "List personal preferences and facts saved from conversations"),
        ("forget", "Withdraw one personal note by ID"),
        (
            "sync",
            "Sync Feishu documents opened yesterday and owned documents updated yesterday",
        ),
        ("inbox", "Show open private follow-ups"),
        ("okr", "Show the latest private Feishu OKR summary"),
        ("track", "Confirm a proposed follow-up by ID"),
        ("snooze", "Postpone an item until YYYY-MM-DD"),
        ("ignore", "Dismiss an item by ID"),
        ("complete", "Mark an item complete by ID"),
    ):
        parser = subparsers.add_parser(name, help=help_text)
        if name in _ACTIONS or name == "forget":
            parser.add_argument("item_id")
        if name == "snooze":
            parser.add_argument("until")
        parser.set_defaults(func=_run)


def _run(args):
    from marlow_cli.config import read_raw_config

    values = [getattr(args, k) for k in ("item_id", "until") if hasattr(args, k)]
    try:
        result = _perform(read_raw_config(), args.memory_command, values, local=True)
    except (ValueError, OSError, RuntimeError) as exc:
        raise SystemExit(
            "Personal memory unavailable. Check settings, authorization and item ID."
        ) from exc
    print(
        result
        if isinstance(result, str)
        else json.dumps(result, ensure_ascii=False, indent=2)
    )
    if isinstance(result, dict) and result.get("status") in {
        "failed",
        "cancelled",
        "partial",
    }:
        raise SystemExit(1)


def _summary_text(text):
    # Feishu titles are untrusted. The gateway extracts attachments even from
    # command responses, including bare local paths and embedded images.
    text = re.sub(
        r"(?i)(?:media|file|audio|image):|\[\[(?:as_document|audio_as_voice)\]\]"
        r"|!\[|<img\b|[\x00-\x09\x0b-\x1f]",
        " ",
        text,
    )
    return re.sub(r"(?<![/:\w.])(~|[a-zA-Z]:)?[/\\](?=[\w./\\-]+\.\w+)", r"\1／", text)


def private_command(config, source, text):
    """Only called after Gateway has established an authenticated owner DM."""
    fields = text.split()
    if not fields:
        return _USAGE
    command, *args = fields
    try:
        result = _perform(config, command, args)
        if command == "inbox" and _writable(config):
            from gateway.personal_followups import verify_route

            verify_route(get_marlow_home(), source, config)
    except (OSError, ValueError, RuntimeError):
        return "无法处理，请检查配置、授权和编号。\n" + _USAGE
    if isinstance(result, dict):
        return "已更新 " + result["id"]
    if not result:
        return "暂时没有可显示的记录。"
    if isinstance(result, str):
        return _summary_text(result)
    lines = []
    for row in result[:15]:
        label = row.get("text") or f"{row['status']} · {row['due']} · {row['title']}"
        # Adapter control tokens must never turn a note into an attachment.
        label = re.sub(r"(?i)(?:media|file|audio|image):|[\x00-\x1f]", " ", label)
        lines.append(f"{row['id']}  {label[:125]}")
    if len(result) > len(lines):
        lines.append(f"共 {len(result)} 项，完整列表可在本机查看。")
    return "\n".join(lines)
