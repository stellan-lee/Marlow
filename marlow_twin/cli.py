"""Thin, lazy CLI surface. Management commands do not start a model."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path


def register(subparsers):
    parser = subparsers.add_parser(
        "twin", help="Operator setup, private coaching and first-pass review"
    )
    parser.add_argument(
        "--json", action="store_true", dest="as_json", help="Machine-readable output"
    )
    commands = parser.add_subparsers(dest="operation")
    init = commands.add_parser(
        "init", help="Activate a dedicated profile. Never replaces existing data."
    )
    init.add_argument("--owner", default="owner")
    init.add_argument("--project", required=True)
    init.add_argument(
        "--model", required=True, help="Responses API model in your project"
    )
    init.add_argument(
        "--guest", action="append", default=[], help="Trusted reader alias, repeatable"
    )
    init.add_argument("--timezone", default="UTC")
    init.add_argument(
        "--sync-seconds",
        type=int,
        default=0,
        help="Optional gateway check interval for an authorized Feishu export (60–86400 seconds)",
    )
    commands.add_parser(
        "doctor", help="Check the profile, dependencies and gateway settings offline"
    )
    ask = commands.add_parser(
        "ask", help="One private message. Use - to read from stdin."
    )
    ask.add_argument("text")
    ask.add_argument(
        "--as-guest", help="Preview the named guest's projection, local terminal only"
    )
    commands.add_parser("chat", help="Interactive first-pass review and coaching")
    sync = commands.add_parser(
        "sync",
        help="Sync the configured local Feishu export and invalidate withdrawals",
    )
    sync.add_argument(
        "--check",
        action="store_true",
        help="Read the local index status without ingesting",
    )
    inspect = commands.add_parser(
        "inspect-index", help="Suggest field mappings using only a SQLite schema"
    )
    inspect.add_argument("path", type=Path)
    legacy = commands.add_parser(
        "import", help="Copy a dedicated 0.3 memory DB into a new Twin profile"
    )
    legacy.add_argument("--from-db", required=True, type=Path)
    identify = commands.add_parser(
        "identify", help="Identify a private bot chat. Does not grant access."
    )
    identify.add_argument("--platform", choices=["feishu", "telegram"], required=True)
    pair = commands.add_parser(
        "pair", help="Verify a new DM binding in-person with a one-time code"
    )
    pair.add_argument("--platform", choices=["feishu", "telegram"], required=True)
    pair.add_argument("--member", required=True)
    recover = commands.add_parser(
        "recover", help="Resume an unfinished terminal request without reposting it"
    )
    recover.add_argument("--as-guest")
    recover.add_argument(
        "--discard",
        action="store_true",
        help="Drop the interrupted local request or its receipt",
    )
    commands.add_parser("deliveries", help="Inspect uncertain sends without replaying")
    settle = commands.add_parser(
        "reconcile", help="Record manually verified transport status. Never resends."
    )
    settle.add_argument("token")
    settle.add_argument(
        "--checked", required=True, choices=["received", "not-received"]
    )
    metrics = commands.add_parser("report", help="Owner's weekly review")
    metrics.add_argument("--weeks-ago", type=int, default=1)
    metrics.add_argument("--baseline-seconds", type=int)
    audit = commands.add_parser(
        "audit", help="Score one owner-checked pair, continuation or recurrence"
    )
    audit.add_argument("dimension", choices=["transfer", "resume", "recurrence"])
    audit.add_argument("sample", help="Stable non-sensitive pair or incident ID")
    audit.add_argument("verdict", choices=["pass", "fail", "pending", "ambiguous"])
    duration = commands.add_parser(
        "time", help="Register an observed interval ending now"
    )
    duration.add_argument(
        "category", choices=["handling", "audit", "teaching", "rework"]
    )
    duration.add_argument("seconds", type=int)


@contextmanager
def _stopped():
    from gateway.status import (
        acquire_gateway_runtime_lock,
        release_gateway_runtime_lock,
    )

    if not acquire_gateway_runtime_lock():
        raise ValueError("请先停止本档案的网关，或使用新的独立档案。")
    try:
        yield
    finally:
        release_gateway_runtime_lock()


def _doctor(settings):
    from .memory_backend import load_engine

    load_engine()
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE VIRTUAL TABLE check_fts USING fts5(body)")
    gateway = "关闭 · 仅本机"
    if settings.gateway:
        from .gateway import parse_gateway

        parsed = parse_gateway(settings)
        gateway = f"{parsed.platform} · {len(parsed.bindings)} 个单聊身份"
    return {
        "项目": settings.project,
        "记忆": "Marlow Memory Engine 0.3.0 · FTS5 可用",
        "本机库": "已有" if settings.database.exists() else "未创建，可导入旧库",
        "模型": settings.model,
        "模型密钥": "已配置，未联网检测"
        if os.getenv("MARLOW_TWIN_API_KEY")
        else "未配置 MARLOW_TWIN_API_KEY",
        "历史原文补查": "允许" if settings.history_to_model else "关闭",
        "网关": gateway,
        "网关定时同步": f"每 {settings.sync_seconds} 秒"
        if settings.sync_seconds
        else "关闭",
        "飞书索引": "待同步检查"
        if (settings.home / "twin-index.json").exists()
        else "未配置",
    }


def _manage(rt, args):
    from .metrics import Metrics

    with rt.session() as mem, mem.atomic():
        op = args.operation
        if op == "deliveries":
            from datetime import datetime
            from zoneinfo import ZoneInfo

            records = []
            zone = ZoneInfo(rt.settings.timezone)
            for row in mem.db.execute(
                """SELECT token,state,updated,work_id,actor,fingerprint,route='local' AS local
                FROM twin_turns WHERE state IN ('sending','unknown')
                ORDER BY seq DESC LIMIT 100"""
            ):
                same_binding = row["fingerprint"] == rt.settings.fingerprint
                records.append(
                    dict(
                        token=row["token"],
                        state=row["state"],
                        updated=row["updated"],
                        updated_at=datetime.fromtimestamp(
                            row["updated"], zone
                        ).isoformat(),
                        work_id=row["work_id"],
                        member=row["actor"] if same_binding else None,
                        channel="local"
                        if row["local"]
                        else (
                            rt.settings.gateway.get("platform", "dm")
                            if same_binding
                            else "previous"
                        ),
                    )
                )
            return records
        if op == "reconcile":
            if not mem.db.execute(
                """UPDATE twin_turns SET state=?,updated=? WHERE token=? AND state IN ('sending','unknown')""",
                ("verified-" + args.checked, mem.now(), args.token),
            ).rowcount:
                raise ValueError("没有匹配的待核实记录。")
            return "已按人工核对结果记账。没有重发。"
        metrics = Metrics(mem.db, timezone=rt.settings.timezone, clock=mem.now)
        if op == "report":
            fn = metrics.weekly if args.as_json else metrics.render
            return fn(weeks_ago=args.weeks_ago, baseline_seconds=args.baseline_seconds)
        if op == "audit":
            metrics.audit(
                args.dimension, args.sample, args.verdict, event=uuid.uuid4().hex
            )
            return "已记录样本复核结果。"
        if op == "time":
            metrics.record(
                args.category + "_time", event=uuid.uuid4().hex, seconds=args.seconds
            )
            return "已记录用时。"
        raise ValueError("请使用 marlow twin --help 查看可用操作。")


def _run(args):
    from .config import initialize, load, prepare_database
    from .runtime import Runtime

    op = getattr(args, "operation", None)
    if args.command != "twin":
        if any(
            getattr(args, x, None)
            for x in (
                "model",
                "provider",
                "image",
                "toolsets",
                "worktree",
                "yolo",
                "resume",
                "continue_last",
                "ignore_user_config",
                "ignore_rules",
                "accept_hooks",
                "session_id",
            )
        ):
            raise ValueError(
                "数字孪生档案只接受纯文字。请用「进度」续办，不接受模型、文件或工具覆盖。"
            )
        return Runtime(load()).local(
            args.oneshot if args.oneshot is not None else args.query
        )
    if op == "init":
        from .memory_backend import load_engine

        load_engine()
        with _stopped():
            cfg = initialize(
                dict(
                    version=1,
                    owner=args.owner,
                    project=args.project,
                    model=args.model,
                    timezone=args.timezone,
                    guests=args.guest,
                    sync_seconds=args.sync_seconds,
                )
            )
        return (
            f"已启用独立档案 · {cfg.project}。配置保存在本档案的 twin.json。\n"
            f"如需导入旧记忆，请在首次聊天前运行 {cfg.command} import --from-db 旧库路径。\n"
            f"设置 MARLOW_TWIN_API_KEY 后可用自然语言初审。输入 {cfg.command} 进入私聊。"
        )
    if op == "inspect-index":
        from .index import inspect_sqlite

        return inspect_sqlite(args.path)
    if op == "identify":
        from .gateway import discover

        with _stopped():
            return asyncio.run(discover(args.platform))
    cfg = load()
    if op == "pair":
        from .pairing import pair

        with _stopped():
            return asyncio.run(pair(cfg, args.platform, args.member))
    if op == "doctor":
        return _doctor(cfg)
    if op == "import":
        from .memory_import import import_database

        with _stopped():
            return import_database(
                args.from_db, prepare_database(cfg), cfg.owner, cfg.project
            )
    rt = Runtime(cfg)
    if op == "recover":
        return rt.recover(args.as_guest, discard=args.discard)
    if op == "ask":
        if args.as_guest is not None and args.as_guest not in cfg.guests:
            raise ValueError("没有该读者。")
        body = sys.stdin.read(8001) if args.text == "-" else args.text
        return rt.local(body, principal=args.as_guest)
    if op in ("chat", None):
        if not sys.stdin.isatty():
            raise ValueError(f"管道输入请用 {cfg.command} ask -")
        print(
            f"Marlow · {cfg.project} · 本人私聊\n直接发需求，或发「教我」加一段做法。帮助 / 进度 / 退出"
        )
        while True:
            try:
                text = input("\n你 › ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return
            if text in ("退出", "/exit", "/quit"):
                return
            if text:
                print("Marlow › " + rt.local(text))
    if op == "sync":
        from .feed import synchronize

        return synchronize(rt, args.check)
    if op == "reconcile":
        with _stopped():
            return _manage(rt, args)
    return _manage(rt, args)


def command(args: argparse.Namespace):
    from .gateway_channels import ChannelError
    from .index import IndexUnavailable
    from .memory_backend import EngineUnavailable, MemoryConflict

    try:
        value = _run(args)
    except EngineUnavailable:
        msg = "未找到兼容的 Marlow Memory Engine 0.3.0。请在当前环境安装私有包，并核对 SQLite FTS5。"
    except FileNotFoundError:
        msg = "缺少配置或输入文件。请检查路径，新档案先运行 marlow twin init --help。"
    except FileExistsError:
        msg = "目标已存在，未覆盖。请选新的档案或核对现有设置。"
    except (ChannelError, IndexUnavailable) as e:
        msg = str(e)
    except MemoryConflict:
        msg = (
            "请安全关闭旧程序并核对源库及 WAL 后重试。"
            if getattr(args, "operation", "") == "import"
            else "操作状态已变化，请查看最新记录。"
        )
    except (PermissionError, ValueError) as e:
        # Only whitelisted local diagnostics. Never echo failed SQL, secrets or user input.
        msg = (
            str(e)
            if type(e) in (ValueError, PermissionError)
            and not getattr(e, "filename", None)
            else "无法验证配置、来源或授权。请检查档案与隐私权限。"
        )
    except (sqlite3.Error, OSError):
        msg = "无法读写本地档案，请检查目录、权限、数据库或可用空间。"
    else:
        if value is not None:
            if getattr(args, "as_json", False) or not isinstance(value, str):
                print(json.dumps(value, ensure_ascii=False, indent=2))
            else:
                print(value)
        return
    print(f"Marlow · {msg}", file=sys.stderr)
    raise SystemExit(2)
