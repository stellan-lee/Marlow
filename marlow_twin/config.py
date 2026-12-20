"""One opt-in profile, one owner and project, explicit readers and model."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TypeGuard
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from marlow_constants import get_marlow_home


def digest(*parts: object) -> str:
    packed = json.dumps(
        parts, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(packed.encode()).hexdigest()


def _fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("twin.json 中有重复字段")
    return result


def _slug(value) -> TypeGuard[str]:
    return isinstance(value, str) and bool(
        re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", value)
    )


def _private(path: Path) -> None:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or os.name != "nt"
        and (info.st_uid != os.geteuid() or info.st_mode & 0o077)
    ):
        raise PermissionError("请使用本人持有的私有普通文件，权限 0600")


def check_private_env(home: Path) -> None:
    path = home / ".env"
    try:
        _private(path)
    except FileNotFoundError:
        return
    except PermissionError:
        raise PermissionError(
            "请检查当前档案的 .env，使用本人持有的普通文件，权限 0600。"
        ) from None


@dataclass(frozen=True)
class Settings:
    home: Path
    owner: str
    project: str
    model: str
    guests: tuple[str, ...] = ()
    timezone: str = "UTC"
    gateway: dict = field(default_factory=dict, repr=False)
    # Historic raw text never leaves the machine just because a key was set.
    history_to_model: bool = False
    fingerprint: str = ""
    sync_seconds: int = 0

    @property
    def database(self) -> Path:
        return self.home / "twin" / "memory.sqlite3"

    @property
    def command(self) -> str:
        if self.home.parent.name == "profiles" and re.fullmatch(
            r"[a-z0-9][a-z0-9_-]{0,63}", self.home.name
        ):
            return f"marlow -p {self.home.name} twin"
        return "marlow twin"

    def identity(self, name: str) -> str:
        if name == self.owner:
            return self.owner
        if name not in self.guests:
            raise PermissionError("未授权的成员")
        # A reused alias must not inherit a prior colleague's grants or tasks.
        platform = {k: v for k, v in self.gateway.items() if k != "bindings"}
        address = self.gateway.get("bindings", {}).get(name)
        return (
            "reader-" + digest(self.owner, self.project, name, platform, address)[:32]
        )

    def current(self) -> bool:
        return self == load(self.home)


def _settings(home: Path, data: dict) -> Settings:
    if (
        not isinstance(data, dict)
        or set(data)
        - {
            "version",
            "owner",
            "project",
            "model",
            "guests",
            "timezone",
            "gateway",
            "history_to_model",
            "sync_seconds",
        }
        or type(data.get("version")) is not int
        or data["version"] != 1
    ):
        raise ValueError("twin.json 版本或字段有误")
    owner, project, model = (data.get(k) for k in ("owner", "project", "model"))
    guests = data.get("guests", [])
    if not (
        _slug(owner)
        and _slug(project)
        and _slug(model)
        and isinstance(guests, list)
        and len(guests) <= 100
        and all(_slug(n) for n in guests)
        and len(set(guests)) == len(guests)
        and owner not in guests
    ):
        raise ValueError(
            "请核对 owner、project、model 和不重复的 guests，使用短英文标识"
        )
    zone = data.get("timezone", "UTC")
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, TypeError, ValueError) as exc:
        raise ValueError("timezone 需要有效的 IANA 时区") from exc
    gateway = data.get("gateway", {})
    if not isinstance(gateway, dict) or not isinstance(
        gateway.get("bindings", {}), dict
    ):
        raise ValueError("gateway 配置有误")
    period = data.get("sync_seconds", 0)
    if type(period) is not int or (period != 0 and not 60 <= period <= 86400):
        raise ValueError("sync_seconds 必须为 0 或 60 到 86400 秒。")
    if type(data.get("history_to_model", False)) is not bool:
        raise ValueError("history_to_model 必须为布尔值")
    return Settings(
        home,
        owner,
        project,
        model,
        tuple(guests),
        zone,
        gateway,
        data.get("history_to_model", False),
        digest(data),
        period,
    )


def is_twin_profile(home: Path | None = None) -> bool:
    """A missing config during replacement must not activate the other runtime."""
    root = home or get_marlow_home()
    return os.path.lexists(root / "twin.json") or os.path.lexists(root / "twin")


def load(home: Path | None = None) -> Settings:
    home = (home or get_marlow_home()).resolve()
    check_private_env(home)
    path = home / "twin.json"
    _private(path)
    state = path.stat()
    if state.st_size > 65536:
        raise ValueError("twin.json 超出大小限制")
    cfg = _settings(
        home, json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_fields)
    )
    changed = path.stat()
    if (state.st_ino, state.st_ctime_ns) != (changed.st_ino, changed.st_ctime_ns):
        raise ValueError("配置正在修改，请重试。")
    return replace(
        cfg, fingerprint=digest(cfg.fingerprint, state.st_ino, state.st_ctime_ns)
    )


def initialize(data: dict, home: Path | None = None) -> Settings:
    home = (home or get_marlow_home()).resolve()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings = _settings(home, data)
    if settings.database.exists():
        raise FileExistsError("该档案已有数据，请复核配置后继续")
    check_private_env(home)
    # Restrict only a just-activated named profile, never an arbitrary
    # operator-specified MARLOW_HOME or a shared workspace.
    if home.parent.name == "profiles" and os.name != "nt" and not is_twin_profile(home):
        if home.stat().st_uid != os.geteuid():
            raise PermissionError("请使用本人持有的独立档案目录。")
        home.chmod(0o700)
    # No overwrite. A reader may see the complete file or no configuration.
    fd, name = tempfile.mkstemp(dir=home, prefix=".twin-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(data, fp, indent=2, ensure_ascii=False)
            fp.write("\n")
            fp.flush()
            os.fsync(fp.fileno())
        os.link(name, home / "twin.json")
    finally:
        os.unlink(name)
    prepare_database(settings)
    return load(home)


def prepare_database(settings: Settings) -> Path:
    path = settings.database
    root = path.parent
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or (
        os.name != "nt" and (info.st_uid != os.geteuid() or info.st_mode & 0o077)
    ):
        raise PermissionError("请检查 twin 数据目录的所有权和 0700 权限")
    for item in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        try:
            _private(item)
        except FileNotFoundError:
            pass
    return path
