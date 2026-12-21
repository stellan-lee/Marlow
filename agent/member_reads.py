"""Fixed argv for narrowly scoped reads in an authenticated member's workspace."""

from __future__ import annotations

import re
import stat

from agent.runtime_cwd import resolve_agent_cwd

GUIDE = """Use single simple read commands directly: pwd, ls, uname, date, whoami,
git --version, or cat/head/tail/wc on one non-sensitive relative workspace file.
Avoid shell pipelines, substitutions and redirects. Other commands need review."""

_FIXED = {
    "pwd": "/bin/pwd",
    "uname": "/usr/bin/uname",
    "uname -a": "/usr/bin/uname",
    "uname -m": "/usr/bin/uname",
    "uname -r": "/usr/bin/uname",
    "uname -s": "/usr/bin/uname",
    "date": "/bin/date",
    "date -u": "/bin/date",
    "whoami": "/usr/bin/whoami",
    "git --version": "/usr/bin/git",
}
_FILES = {"ls": "/bin/ls", "cat": "/bin/cat", "head": "/usr/bin/head",
          "tail": "/usr/bin/tail", "wc": "/usr/bin/wc"}
_SENSITIVE = re.compile(
    r"secret|credential|token|password|passwd|private|kubeconfig|authorized_keys|cookie|"
    r"id_(?:rsa|dsa|ecdsa|ed25519)|api[-_]?key|(?:^|\.)(?:auth|env|pem|key|p12|pfx|jks|keychain|netrc)(?:\.|$)",
    re.I,
)


def _workspace_path(name: str, *, listing: bool) -> bool:
    path = resolve_agent_cwd()
    for part in name.removeprefix("./").split("/"):
        if not re.fullmatch(r"\w[\w.-]*", part) or _SENSITIVE.search(part):
            return False
        path /= part
        try:
            info = path.lstat()
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode):
            return False
    return ((listing and stat.S_ISDIR(info.st_mode))
            or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1))


def read_argv(command: str) -> list[str] | None:
    """None means normal approval. Call only inside the pinned member cwd."""
    if not isinstance(command, str) or not command.isprintable() or not command.strip():
        return None
    tool, *args = command.split()
    fixed = _FIXED.get(" ".join([tool, *args]))
    if fixed:
        return [fixed, *args]
    if tool not in _FILES:
        return None
    argv = [_FILES[tool], *args]
    if tool == "ls":
        if args and re.fullmatch("-[alhA1]+", args[0]):
            args.pop(0)
        if not args or args in (["."], ["./"]):
            return argv
    elif tool in ("head", "tail") and len(args) == 3:
        if args[0] != "-n" or not re.fullmatch("[1-9][0-9]{0,2}", args[1]):
            return None
        args = args[2:]
    elif tool == "wc" and args and re.fullmatch("-[clmw]+", args[0]):
        args.pop(0)
    if len(args) != 1 or not _workspace_path(args[0], listing=tool == "ls"):
        return None
    return argv
