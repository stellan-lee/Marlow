"""Cold restarts with a real engine and a worker that never unwinds its stack."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

from marlow_twin import cli, config
from marlow_twin.feed import synchronize
from marlow_twin.memory import MemoryConflict
from marlow_twin.runtime import Runtime

pytest.importorskip("marlow_memory")

_EXIT = 91


def _worker():
    stage, token = sys.argv[1:]

    class StopInModel:
        def complete(self, **kwargs):
            assert stage == "extract"
            assert "PRIVATE" in kwargs["payload"]["source"]
            os._exit(_EXIT)

    class StopBeforeCommit(Runtime):
        @staticmethod
        def _ready(t, reply):
            Runtime._ready(t, reply)
            # Confirm we really reached the gap after both writes but before
            # the transaction making the work and its reply durable.
            assert t.db.in_transaction and len(t.mem.cards()) == 1
            assert (
                t.one("SELECT state FROM twin_turns WHERE token=?", token)[0] == "ready"
            )
            assert not t.one("SELECT 1 FROM twin_previews")
            os._exit(_EXIT)

    worker = StopBeforeCommit if stage == "before_commit" else Runtime
    rt = worker(config.load(), provider=StopInModel())
    rt.process(token)
    assert stage in ("ready", "sending", "unknown", "sent")
    if stage != "ready":
        assert "已保存" in rt.claim(token)
        if stage != "sending":
            rt.finish(token, "receipt" if stage == "sent" else None)
    os._exit(_EXIT)


if __name__ == "__main__":
    _worker()


def _crash(home, token, stage):
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), stage, token],
        env={
            "HOME": str(home.parent),
            "MARLOW_HOME": str(home),
            "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
            "PYTHONUTF8": "1",
        },
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == _EXIT, result.stderr


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "isolated profile"
    config.initialize(
        dict(version=1, owner="owner", project="trial", model="test"), path
    )
    return path


def _confirm(body):
    match = re.search("确认 [0-9a-f]{6}", body)
    assert match, body
    return match[0]


@pytest.mark.parametrize(
    "stage", ["before_commit", "ready", "sending", "unknown", "sent"]
)
def test_confirmation_and_outbox_survive_abrupt_exit(home, stage):
    rt = Runtime(config.load(home))
    preview = rt.local("教我 材料不全 | 向提交人追问 | PRIVATE", route="dm")
    event = ("owner", "dm", "first", _confirm(preview))
    token = rt.accept(*event)
    following = rt.accept("owner", "dm", "second", "记忆")
    _crash(home, token, stage)
    rt = Runtime(config.load(home))
    uncommitted = stage == "before_commit"
    with rt.session() as mem:
        assert mem.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not mem.db.execute("PRAGMA foreign_key_check").fetchall()
        assert len(mem.cards()) == (0 if uncommitted else 1)
        assert (
            bool(mem.db.execute("SELECT 1 FROM twin_previews").fetchone())
            == uncommitted
        )
        state, receipt, body = mem.db.execute(
            "SELECT state,receipt,body FROM twin_turns WHERE token=?", (token,)
        ).fetchone()
        assert state == ("accepted" if uncommitted else stage)
        assert receipt == ("receipt" if stage == "sent" else None)
        assert bool(body) == (state in ("accepted", "ready"))
    assert rt.accept(*event) is None
    if state in ("accepted", "ready"):
        assert rt.pending()[0] == (token, "owner", "dm")
        with pytest.raises(MemoryConflict):
            rt.process(following)
        rt.process(token)
        assert "已保存" in rt.claim(token)
        rt.finish(token, "received")
    if state in ("sending", "unknown"):
        assert rt.claim(token) is None and rt.pending() == [(following, "owner", "dm")]
        records = cli._manage(rt, SimpleNamespace(operation="deliveries"))
        assert [(r["token"], r["state"]) for r in records] == [(token, state)]
        assert "PRIVATE" not in str(records)
        settle = SimpleNamespace(operation="reconcile", token=token, checked="received")
        cli._manage(rt, settle)
        with pytest.raises(ValueError):
            cli._manage(rt, settle)
    assert rt.pending() == [(following, "owner", "dm")]
    assert rt.claim(token) is None
    rt.process(following)
    assert "向提交人追问" in rt.claim(following)
    rt.finish(following, "received")
    assert not rt.pending() and not rt.accept(*event)
    with rt.session() as mem:
        (card,) = mem.cards()
        assert card.version == 1 and card.why == "PRIVATE"
        assert not mem.db.execute("SELECT 1 FROM twin_previews").fetchone()


def test_interrupted_extraction_does_not_replay_private_excerpt(home):
    spec = dict(
        owner="owner",
        project="trial",
        tenant="example",
        documents=["doc"],
        path="feed.jsonl",
        format="jsonl",
        mode="snapshot",
    )
    cfg = home / "twin-index.json"
    cfg.write_text(json.dumps(spec), encoding="utf-8")
    cfg.chmod(0o600)
    doc = dict(
        tenant="example", document_id="doc", revision_id=1, raw_content="PRIVATE"
    )
    (home / "feed.jsonl").write_text(json.dumps(doc) + "\n", encoding="utf-8")
    rt = Runtime(config.load(home))
    assert synchronize(rt)["active"] == 1
    command = re.search(r"提炼 fs_[a-f0-9]+ \d+", rt.local("飞书 PRIVATE"))
    assert command
    token = rt.accept("owner", "local", "confirm", _confirm(rt.local(command[0])))
    _crash(home, token, "extract")

    class FailOnReplay:
        def complete(self, **kwargs):
            pytest.fail("Reusing an old confirmation resent a private excerpt")

    rt = Runtime(config.load(home), provider=FailOnReplay())
    assert token == rt.pending()[0][0]
    result = rt.recover()
    assert result and "PRIVATE" not in result
    assert not rt.pending()
    with rt.session() as mem:
        assert not mem.cards()
    assert "PRIVATE" in rt.local(command[0])  # owner can explicitly start again


def test_uncertain_receipt_is_identifiable_but_does_not_rebind_old_member(home):
    settings = config.load(home)
    rt = Runtime(settings)
    token = rt.accept(settings.owner, "private-route", "my-message-id", "帮助")
    rt.process(token)
    assert rt.claim(token)
    rt.finish(token, None)
    args = SimpleNamespace(operation="deliveries")
    (record,) = cli._manage(rt, args)
    assert record["member"] == settings.owner and record["channel"] == "dm"
    assert "T" in record["updated_at"] and record["token"] == token
    assert "private-route" not in str(record) and "my-message" not in str(record)
    path = home / "twin.json"
    path.write_text(path.read_text() + "\n")
    (changed,) = cli._manage(Runtime(config.load(home)), args)
    assert changed["member"] is None and changed["channel"] == "previous"
