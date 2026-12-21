"""Install bundled speech plugins locally, without modifying the gateway environment."""

from __future__ import annotations

from importlib import import_module
import os
from pathlib import Path
import tempfile

from agent.codex_environment import _private_directory
from marlow_constants import get_marlow_home
from utils import interprocess_file_lock

_PROVIDERS = {"stt": "whisper", "tts": "macos"}


def _source(kind):
    return (
        Path(__file__).resolve().parents[1]
        / "plugins"
        / "voice"
        / _PROVIDERS[kind]
        / "__init__.py"
    )


def _target(profile, kind):
    if kind not in _PROVIDERS:
        raise ValueError("Unknown speech plugin")
    return profile / "voice-addons" / (kind + ".py")


def installed(profile, kind):
    path = _target(profile, kind)
    return (
        not path.is_symlink()
        and not path.parent.is_symlink()
        and path.is_file()
        and path.read_bytes() == _source(kind).read_bytes()
    )


def _provider(kind):
    # The installed copy pins the allowed local implementation. Load code only
    # from the bundled plugin package, never a writable profile or remote URL.
    return import_module("plugins.voice." + _PROVIDERS[kind])


def provider(profile, kind):
    if not installed(profile, kind):
        raise RuntimeError("Speech plugin is not installed")
    return _provider(kind)


def install(profile, kind):
    path = _target(profile, kind)
    root = _private_directory(path.parent)
    with interprocess_file_lock(root / ".lock"):
        if installed(profile, kind):
            return
        source = _source(kind).read_bytes()
        _provider(kind).probe()
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as f:
            tmp = Path(f.name)
            try:
                f.write(source)
                f.flush()
                os.fsync(f.fileno())
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)


def remove(profile, kind):
    path = _target(profile, kind)
    with interprocess_file_lock(_private_directory(path.parent) / ".lock"):
        path.unlink(missing_ok=True)


def _run(args):
    profile = get_marlow_home()
    for kind in _PROVIDERS if args.component == "all" else [args.component]:
        try:
            if args.operation == "install":
                install(profile, kind)
            elif args.operation == "remove":
                remove(profile, kind)
            print(
                f"{kind} ({_PROVIDERS[kind]})",
                "installed" if installed(profile, kind) else "not installed",
            )
        except Exception:
            raise SystemExit(
                f"{kind} unavailable. Check local dependencies and profile permissions."
            ) from None


def register(subparsers):
    parser = subparsers.add_parser(
        "voice", help="Manage optional offline voice plugins"
    )
    actions = parser.add_subparsers(dest="operation", required=True)
    for name in ("status", "install", "remove"):
        action = actions.add_parser(name)
        if name == "status":
            action.set_defaults(component="all")
        else:
            action.add_argument("component", choices=("stt", "tts", "all"))
    parser.set_defaults(func=_run)
