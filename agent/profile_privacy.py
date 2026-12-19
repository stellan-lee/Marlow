"""Twin data boundaries shared by the legacy CLI, work agent and cleanup."""

import json
import re
import stat
from pathlib import Path


TWIN_ROOTS = frozenset({"twin", "twin.json", "twin-feishu", "twin-index.json"})


def twin_root_entry(name: str) -> bool:
    """Reserved at profile roots only, including atomic init and pairing files."""
    name = name.casefold()
    return name in TWIN_ROOTS or bool(
        re.fullmatch(r"\.(?:twin|pair)-[a-z0-9_]{8}", name)
    )


def twin_feed_path(profile: Path) -> Path | None:
    """Read the configured name only. Relative paths move with the profile."""
    config = profile / "twin-index.json"
    try:
        info = config.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            return None
        with config.open("rb") as stream:
            data = json.loads(stream.read(65537))
        name = data.get("path") if isinstance(data, dict) else None
        if not isinstance(name, str) or not name or not name.isprintable():
            return None
        return Path(name).expanduser()
    except (OSError, ValueError, RuntimeError):
        # Even without a usable feed path, the reserved state stays protected.
        return None


def twin_feed_files(profile: Path) -> frozenset[Path]:
    """Find the configured raw feed and SQLite journals without opening the feed."""
    path = twin_feed_path(profile)
    if path is None:
        return frozenset()
    source = (profile / path).resolve()
    return frozenset(
        Path(str(source) + suffix) for suffix in ("", "-wal", "-shm", "-journal")
    )


def protects_twin(profile: Path, path: Path, *, include_parents: bool = False) -> bool:
    """Check default and named profiles. Directory grants/deletions include descendants."""
    if profile.parent.name == "profiles":
        profile = profile.parent.parent
    if not path.is_relative_to(profile):
        return False
    parts = path.relative_to(profile).parts
    if len(parts) >= 2 and parts[0] == "profiles":
        profile = profile.joinpath(*parts[:2])
        parts = parts[2:]
    if parts and twin_root_entry(parts[0]):
        return True
    return any(
        path == source or (include_parents and source.is_relative_to(path))
        for source in twin_feed_files(profile)
    )
