"""Only reviewed forms of read-only utilities bypass member approval."""

import os
from pathlib import Path

import pytest

from agent.member_reads import read_argv
from agent.runtime_cwd import _SESSION_CWD, set_session_cwd


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    root = tmp_path / "team"
    root.mkdir()
    (root / "docs").mkdir()
    (root / "docs" / "report.txt").write_text("progress")
    (root / "notes.md").write_text("notes")
    monkeypatch.setenv("PATH", str(tmp_path))
    token = set_session_cwd(str(root))
    try:
        yield root
    finally:
        _SESSION_CWD.reset(token)


@pytest.mark.parametrize("command", [
    "pwd", "ls", "ls -la", "ls -lh docs", "uname -a", "uname -m", "ls -al ./", "date", "date -u", "whoami",
    "git --version", "cat notes.md", "head -n 5 docs/report.txt", "tail notes.md",
    "wc -l notes.md", "wc -w ./notes.md",
])
def test_fixed_argv_without_path_search(workspace, command):
    argv = read_argv(command)
    assert Path(argv[0]).parent in (Path("/bin"), Path("/usr/bin"))
    assert Path(argv[0]).name == command.split()[0]
    assert argv[1:] == command.split()[1:]


@pytest.mark.parametrize("command", [
    "", " pwd; id", "pwd\nrm file", "ls|whoami", "ls > x", "ls $(pwd)", "ls *", "ls -R",
    "ls ..", "ls /", "ls -L docs", "cat ../other", "cat $HOME/file", "cat /etc/passwd",
    "cat -", "cat", "cat notes.md > output", "cat docs/../notes.md", "cat notes.md && ls",
    "head -n -5 notes.md", "tail -f notes.md", "wc --files0-from=notes.md", "uname --help",
    "date 12301200", "date -s tomorrow", "git -c x=y --version", "git status", "sh -c pwd",
    "env", "python --version", "kubectl get pods", "pwd >output", "whoami &", "cat docs",
])
def test_unrecognized_or_mutating_requests_require_review(workspace, command):
    assert read_argv(command) is None


@pytest.mark.parametrize("name", [
    ".env", ".kube/config", "id_ed25519", "credentials.json", "auth.json", "private.key", "api_token",
    "prod.pem", "Secrets.yaml", "kubeconfig", "data/.ssh/config", "archive.env.local",
])
def test_sensitive_names_require_review(workspace, name):
    path = workspace / name
    path.parent.mkdir(exist_ok=True, parents=True)
    path.touch()
    assert read_argv("cat " + name) is None


def test_links_and_special_files_are_not_direct_reads(workspace):
    (workspace / "alias").symlink_to(workspace / "notes.md")
    (workspace / "linked").symlink_to(workspace / "docs", target_is_directory=True)
    (workspace / "shared").hardlink_to(workspace / "notes.md")
    os.mkfifo(workspace / "pipe")
    for name in ("alias", "linked/report.txt", "shared", "pipe"):
        assert read_argv("cat " + name) is None
    assert read_argv("ls linked") is None
