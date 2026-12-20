"""Install the current checkout and an operator-supplied engine into a fresh venv."""

from __future__ import annotations

import argparse
import hashlib
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import zipfile
from email.parser import BytesParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXTRAS = {"feishu": "feishu", "telegram": "messaging"}


def _stage_engine(source: Path, stage: Path, expected: str | None) -> Path:
    # Always install the bytes we inspected. Never resolve the engine by name.
    if source.suffix != ".whl" or not source.is_file():
        raise ValueError("请用 --engine-wheel 指定已核验的本机 .whl 文件。")
    wheel = stage / source.name
    shutil.copyfile(source, wheel)
    with wheel.open("rb") as fp:
        checksum = hashlib.file_digest(fp, "sha256").hexdigest()
    if expected is not None and checksum != expected.lower():
        raise ValueError("引擎文件与提供的 SHA-256 不符，请核对来源。")
    with zipfile.ZipFile(wheel) as archive:
        names = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
        if len(names) != 1:
            raise ValueError("无法确认引擎的包信息。")
        meta = BytesParser().parsebytes(archive.read(names[0]))
        if meta["Name"] != "marlow-memory-engine" or meta["Version"] != "0.3.0":
            raise ValueError("此版本需要 Marlow Memory Engine 0.3.0。")
    print(f"引擎 SHA-256  {checksum}", flush=True)
    return wheel


def _source_copy(stage: Path) -> None:
    """A clean non-editable build, never writing build products to the checkout."""
    import tomllib

    stage.mkdir()
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    packages = cfg["tool"]["setuptools"]
    modules = [f"{module}.py" for module in packages["py-modules"]]
    for name in ("pyproject.toml", "uv.lock", "LICENSE", "README.md", *modules):
        shutil.copyfile(ROOT / name, stage / name)
    for name in packages["packages"]["find"]["include"]:
        if "." not in name:
            shutil.copytree(
                ROOT / name,
                stage / name,
                ignore=shutil.ignore_patterns(".*", "__pycache__", "*.pyc"),
            )


def _verify(target: Path, platform: str | None, scratch: Path) -> None:
    # Do not open the operator's real profile, even when a shell has keys set.
    home = scratch / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "MARLOW_HOME": str(home / "profiles" / "check"),
        "PATH": os.defpath,
        "PYTHONUTF8": "1",
        "PYTHONNOUSERSITE": "1",
    }
    binary = target / "bin"
    check = "from marlow_twin.memory_backend import load_engine; load_engine()"
    if platform:
        module = "lark_oapi" if platform == "feishu" else "telegram"
        check += f"; import {module}; import marlow_twin.gateway"
    for command in (
        [binary / "python", "-I", "-c", check],
        [binary / "marlow", "twin", "init", "--project", "check", "--model", "offline"],
        [binary / "marlow", "twin", "doctor"],
        [binary / "marlow", "twin", "ask", "记忆"],
    ):
        subprocess.run(
            command,
            check=True,
            env=env,
            cwd=home,
            stdout=subprocess.DEVNULL,
            timeout=45,
        )


def install(args: argparse.Namespace) -> Path:
    if sys.platform not in ("linux", "darwin") or sys.version_info < (3, 11):
        raise ValueError("请用 macOS 或 Linux 上的 Python 3.11 或更高版本运行。")
    uv = shutil.which("uv")
    if not uv:
        raise ValueError("需要 uv。请先安装 uv，再重新运行这条命令。")
    destination = args.env_dir.expanduser().absolute()
    target = destination.parent.resolve() / destination.name
    if os.path.lexists(target):
        raise ValueError("目标目录已存在，请用 --env-dir 选择一个全新的位置。")

    # Leave the active virtualenv and all uv install/prefix overrides out.
    build_env = {
        key: os.environ[key]
        for key in (
            "PATH",
            "HOME",
            "TMPDIR",
            "UV_CACHE_DIR",
            "XDG_CACHE_HOME",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "HTTPS_PROXY",
            "HTTP_PROXY",
            "NO_PROXY",
            "https_proxy",
            "http_proxy",
            "no_proxy",
        )
        if key in os.environ
    }
    build_env["UV_PROJECT_ENVIRONMENT"] = str(target)
    with tempfile.TemporaryDirectory(prefix="marlow-install-") as tmp:
        stage = Path(tmp)
        project = stage / "project"
        wheel = _stage_engine(args.engine_wheel.expanduser(), stage, args.sha256)
        _source_copy(project)
        sync = [
            uv,
            "--no-config",
            "sync",
            "--locked",
            "--no-editable",
            "--no-python-downloads",
            "--link-mode",
            "copy",
            "--python",
            sys.executable,
        ]
        if args.platform:
            sync.extend(["--extra", EXTRAS[args.platform]])
        if args.offline or os.environ.get("UV_OFFLINE") == "1":
            sync.append("--offline")
        # Exclusive create. Never clean up a destination we did not create.
        target.mkdir(mode=0o700, parents=True)
        created = target.lstat()
        try:
            print("1/3  按 uv.lock 安装 Marlow 和所选渠道。", flush=True)
            subprocess.run(sync, check=True, cwd=project, env=build_env)
            print("2/3  从本机安装私有引擎。", flush=True)
            python = target / "bin" / "python"
            subprocess.run(
                [
                    uv,
                    "--no-config",
                    "--offline",
                    "--no-cache",
                    "pip",
                    "install",
                    "--python",
                    python,
                    "--no-index",
                    "--no-deps",
                    "--link-mode",
                    "copy",
                    wheel,
                ],
                check=True,
                cwd=stage,
                env=build_env,
            )
            subprocess.run(
                [uv, "--no-config", "--offline", "pip", "check", "--python", python],
                check=True,
                cwd=stage,
                env=build_env,
            )
            print("3/3  用临时档案验证模型入口和本地记忆，跳过联网推理。", flush=True)
            _verify(target, args.platform, stage)
        except BaseException:
            if os.path.lexists(target) and os.path.samestat(created, target.lstat()):
                shutil.rmtree(target)
            raise
    return target / "bin" / "marlow"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--engine-wheel",
        required=True,
        type=Path,
        help="Verified local Memory Engine 0.3.0 wheel",
    )
    parser.add_argument(
        "--sha256", help="Expected wheel SHA-256 from the approved publisher"
    )
    parser.add_argument("--platform", choices=EXTRAS, help="Omit for terminal-only use")
    parser.add_argument(
        "--env-dir",
        type=Path,
        default=ROOT / ".venv-twin",
        help="New virtual environment path",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Use cached build and application dependencies only",
    )
    args = parser.parse_args()
    try:
        command = shlex.quote(str(install(args)))
    except (OSError, ValueError, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
        print(f"安装未完成。{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print("\n安装检查通过。以下为新建独立档案的示例。请先设置 MODEL_ID 为可用模型名。")
    print(f"M={command}")
    print('"$M" profile create review --no-alias --no-skills')
    print(
        '"$M" -p review twin init --owner me --project pilot --model "${MODEL_ID:?请先设置 MODEL_ID}"'
    )
    print('"$M" -p review twin doctor')
    if args.platform:
        print("请按 docs/twin-gateway.md 配置档案凭证并先绑定本人和同事。")
    else:
        print("请按 docs/twin-install.md 配置档案凭证。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
