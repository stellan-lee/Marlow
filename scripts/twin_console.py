"""Operator shortcuts for the installed Twin CLI. No alternate chat or model path."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
import subprocess
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from marlow_cli.profiles import get_profile_dir, validate_profile_name
from marlow_twin.config import _slug, check_private_env, load
from marlow_twin.index import inspect_sqlite
from marlow_twin.index_source import Export, IndexUnavailable


def prompt(title, default=""):
    value = input(title + (f" [{default}]" if default else "") + " › ").strip()
    return value or default


def cli(*args):
    binary = Path(sys.executable).parent / "marlow"
    subprocess.run([binary, *args], check=True)


def setup(name, root):
    if os.path.lexists(root):
        raise ValueError("同名档案已经存在，不能覆盖。")
    print("只在本机创建新档案，不会启动机器人。导入旧库请沿用原来的本人代号和项目。")
    owner = prompt("本人代号", "me")
    project = prompt("项目", "pilot")
    model = prompt("可用的 API 模型名，暂不联网可留空", "offline")
    zone = prompt("周报时区", "Asia/Shanghai")
    if not all(_slug(x) for x in (owner, project, model)):
        raise ValueError("代号、项目和模型请用简短英文、数字、点、连字符或下划线。")
    ZoneInfo(zone)
    print(f"准备创建 {name} · {owner} · {project} · {model} · {zone}")
    if prompt("输入 yes 创建，其余返回") != "yes":
        return False
    cli("profile", "create", name, "--no-alias", "--no-skills")
    cli(
        "-p",
        name,
        "twin",
        "init",
        "--owner",
        owner,
        "--project",
        project,
        "--model",
        model,
        "--timezone",
        zone,
    )
    return True


def coordinates(root):
    """Only create a blank template. Never capture, print or overwrite a key."""
    check_private_env(root)
    path = root / ".env"
    if not path.exists():
        with open(
            path,
            "x",
            encoding="utf-8",
            opener=lambda p, flags: os.open(p, flags, 0o600),
        ) as f:
            f.write(
                "# Only uncomment the values you need. Keep this file private.\n"
                "# MARLOW_TWIN_API_KEY=\n# FEISHU_APP_ID=\n# FEISHU_APP_SECRET=\n"
            )
    print(
        f"在本机用纯文本编辑器打开 {path}，只为填好的字段移除开头的 #。权限需为 0600。"
    )
    print(f"核对 {root / 'twin.json'} 的 model 字段。offline 需换成实际可用的模型名。")
    print("请勿在聊天里粘贴密钥。配置后先检查档案，再按 docs/twin-gateway.md 配对。")


def configure_feed(cfg):
    """First connection only. Inspect schema names, never infer authorization."""
    dest = cfg.home / "twin-index.json"
    if os.path.lexists(dest) or (cfg.home / "twin-feishu" / "index.sqlite3").exists():
        raise IndexUnavailable("此档案已有索引或配置，请先核对原有来源。")
    raw = prompt("输入飞书导出的本机路径，留空返回")
    if not raw:
        return False
    src = Path(raw).expanduser().absolute()
    if (
        not src.is_file()
        or src.is_symlink()
        or src.resolve().is_relative_to(cfg.home / "twin-feishu")
    ):
        raise IndexUnavailable("请指定上游导出的普通文件。")
    fmt = prompt(
        "格式 sqlite 或 jsonl", "jsonl" if src.suffix.lower() == ".jsonl" else "sqlite"
    )
    data = dict(owner=cfg.owner, project=cfg.project, path=str(src), format=fmt)
    if fmt == "sqlite":
        tables = inspect_sqlite(src)["tables"]
        if not tables:
            raise IndexUnavailable("没有可检查的普通表。")
        for t in tables:
            print(
                t["table"],
                "请补充 " + ", ".join(t["missing"]) if t["missing"] else "可核对字段",
            )
        table = prompt("输入要接入的表名")
        proposal = next((t for t in tables if t["table"] == table), None)
        if not proposal or proposal["missing"]:
            raise IndexUnavailable(
                "请根据 docs/twin-index.md 核对缺失或冲突的字段。没有保存。"
            )
        data.update(table=table, fields=proposal["fields"])
    elif fmt != "jsonl":
        raise IndexUnavailable("只支持 sqlite 和 jsonl。")

    def ids(title):
        return [
            s.strip() for s in prompt(title).replace("，", ",").split(",") if s.strip()
        ]

    data.update(
        mode=prompt("完整快照填 snapshot，保留完整增量日志且含撤回事件填 delta"),
        tenant=prompt("获准的飞书租户标识"),
        chats=ids("获准的会话 ID，逗号分隔，没有请留空"),
        documents=ids("获准的文档 ID，逗号分隔，没有请留空"),
    )
    body = json.dumps(data, ensure_ascii=False, indent=2).encode() + b"\n"
    if len(body) > 65536:
        raise IndexUnavailable("索引配置过长。")
    Export.parse(body, cfg.home, cfg.owner, cfg.project)
    print(body.decode())
    print(
        "请逐项核对版本、撤回字段和授权范围。只同步到本机，回顾时再决定是否交给模型。"
    )
    if prompt("输入 sync 保存配置并首次同步") != "sync":
        return False
    if not cfg.current():
        raise IndexUnavailable("档案在配置期间已变化，请核对后重试。")
    fd, path = tempfile.mkstemp(dir=cfg.home)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(body)
            out.flush()
            os.fsync(out.fileno())
        os.link(path, dest)
    finally:
        os.unlink(path)
    print(f"已保存 {dest}。如果同步失败，请按 docs/twin-index.md 核对这个文件。")
    return True


def console():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("请在本机交互终端使用。")
    print("Marlow Twin  ·  需求初审")
    while True:
        name = prompt("独立档案名，输入 / 退出", "review")
        if name == "/":
            return
        if name == "default":
            print("请用独立档案名。")
            continue
        validate_profile_name(name)
        root = get_profile_dir(name)
        if root.is_symlink() or (root.exists() and not (root / "twin.json").is_file()):
            print("这个名称已被占用。现有档案保持原状，请换一个名字。")
            continue
        if not root.exists() and not setup(name, root):
            continue
        break
    while True:
        cfg = load(root)
        print(
            f"\n{name}  ·  项目 {cfg.project}  ·  本人 {cfg.owner}  ·  模型 {cfg.model}"
        )
        if not cfg.database.exists():
            print("有旧库请先选 7。首次聊天或同步会创建新库。")
        if not cfg.gateway:
            print("想让同事使用某条判断，请先配对本人和同事，再教这条判断。")
        print("1 本人私聊   2 检查档案   3 配置说明   4 飞书配对")
        print("5 运行网关   6 同步索引   7 导入旧库   8 核对投递   0 退出")
        choice = prompt("选择", "1")
        try:
            if choice == "0":
                return
            if choice == "3":
                coordinates(root)
                continue
            if choice == "1":
                print(
                    "离线可发「教我 条件 | 做法 | 原因」。发「帮助」看用法，发「退出」回菜单。"
                )
                if cfg.model == "offline":
                    print("本次只用本地记忆。选 3 查看自然语言初审的配置步骤。")
            if choice == "4":
                user = prompt("先绑定本人，再单独绑定同事。请输入本次成员代号")
                if not _slug(user):
                    print("请输入简短、唯一的成员代号。")
                    continue
                cli(
                    "-p", name, "twin", "pair", "--platform", "feishu", "--member", user
                )
            elif choice == "5":
                if (
                    prompt("将连接已配置的机器人并回复已绑定成员。输入 run 启动")
                    == "run"
                ):
                    cli("-p", name, "gateway", "run")
            elif choice == "7":
                if cfg.database.exists():
                    print("当前已有库，不能覆盖。请用新的独立档案导入。")
                    continue
                source = prompt("已有单项目 Memory Engine 0.3.0 数据库路径，留空返回")
                if source:
                    cli(
                        "-p",
                        name,
                        "twin",
                        "import",
                        "--from-db",
                        str(Path(source).expanduser().absolute()),
                    )
            elif choice in ("1", "2", "6", "8"):
                if choice == "6" and not os.path.lexists(root / "twin-index.json"):
                    if (
                        not cfg.database.exists()
                        and prompt(
                            "同步会新建数据库。需要导入旧库请先选 7。输入 new 使用新库"
                        )
                        != "new"
                    ):
                        continue
                    if not configure_feed(cfg):
                        continue
                cli(
                    "-p",
                    name,
                    "twin",
                    {"1": "chat", "2": "doctor", "6": "sync", "8": "deliveries"}[
                        choice
                    ],
                )
            else:
                print("请输入菜单里的数字。")
        except IndexUnavailable as e:
            print(str(e))
        except subprocess.CalledProcessError:
            print("请核对上面的提示。没有自动重试。")


if __name__ == "__main__":
    try:
        console()
    except (EOFError, KeyboardInterrupt):
        print()
    except (ValueError, OSError, ZoneInfoNotFoundError, subprocess.CalledProcessError):
        raise SystemExit("请核对档案名称、目录、配置权限和时区，再重新启动。") from None
