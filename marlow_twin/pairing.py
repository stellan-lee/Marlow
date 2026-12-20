"""Local-only enrollment. The operator holds the profile lock for this command."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time

from .config import Settings, _fields, _settings
from .gateway import discover, parse_gateway


def _current(settings: Settings) -> None:
    if not settings.current():
        raise ValueError("配对期间档案有变化。请检查最新内容后重新配对。")


def _commit(settings: Settings, data: dict) -> None:
    # Use a same-directory private regular file. Do not follow a symlink
    # installed over twin.json while the operator is reviewing the address.
    body = json.dumps(data, ensure_ascii=False, indent=2).encode() + b"\n"
    if len(body) > 65536:
        raise ValueError("档案超过大小上限，未添加绑定。")
    fd, name = tempfile.mkstemp(dir=settings.home, prefix=".pair-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        _current(settings)
        os.replace(name, settings.home / "twin.json")
    finally:
        Path(name).unlink(missing_ok=True)


async def pair(settings: Settings, platform: str, principal: str) -> str:
    """Only add a previously unbound private address, after human verification."""
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise ValueError("配对需要交互终端。请在本机运行，不要使用管道或重定向。")
    _current(settings)
    data = json.loads(
        (settings.home / "twin.json").read_text(encoding="utf-8"),
        object_pairs_hook=_fields,
    )
    owner = principal == settings.owner
    previous = settings.gateway
    if previous:
        if parse_gateway(settings).platform != platform:
            raise ValueError("此档案已经使用其他平台，请选择原平台。")
    elif not owner:
        raise ValueError("请先绑定本人，再邀请同事。")
    bindings = previous.get("bindings", {})
    if principal in bindings:
        raise ValueError("此成员已有绑定，未覆盖原会话。")
    if not owner and principal not in settings.guests:
        data.setdefault("guests", []).append(principal)
    _settings(settings.home, data)  # validate the proposed alias before issuing a code
    _current(settings)

    print(
        f"项目 {settings.project} · 正在核对{'本人' if owner else '同事'} {principal}。"
        "请勿向其他人透露短码。",
        file=sys.stderr,
    )
    found = await discover(platform)
    _current(settings)
    address = found["binding"]
    account = {k: v for k, v in found.items() if k != "binding"}
    if account["platform"] != platform or (
        previous and account != {k: v for k, v in previous.items() if k != "bindings"}
    ):
        raise ValueError("机器人或租户与档案不符，未添加绑定。")
    data["gateway"] = {**account, "bindings": {**bindings, principal: address}}
    cfg = parse_gateway(_settings(settings.home, data))
    scope = (
        "此人能查看私人记忆、教学、发布和撤回建议。请确认是你本人发送短码。"
        if owner
        else "此人能发起初审。不会自动获得私人记忆和先前的分享。请另行核对本人身份。"
    )
    start = time.monotonic()
    phrase = f"绑定 {principal}"
    print(
        f"\n{platform} · {cfg.account}"
        + (f" · 租户 {cfg.tenant}" if cfg.tenant else "")
        + f"\n用户 {address['user_id']} · 私聊 {address['chat_id']}\n{scope}\n"
        "修改档案会使原有未完成草稿失效。\n"
        + f"核对无误后在两分钟内输入「{phrase}」，其他输入取消。",
        file=sys.stderr,
        flush=True,
    )
    if sys.stdin.readline(128).strip() != phrase or time.monotonic() - start >= 120:
        raise ValueError("未确认或确认超时，没有保存绑定。")
    _commit(settings, data)
    return (
        f"已绑定 {principal} 的私聊。其他成员请逐一配对。"
        "完成配对后启动网关，再为已绑定的同事教学和发布。"
    )
