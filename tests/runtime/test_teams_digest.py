import json
from datetime import datetime, timedelta, timezone

import pytest

from agent import teams_digest as digest, teams_history as history

WHEN = datetime(2026, 12, 22, tzinfo=timezone(timedelta(hours=8)))
NOW = int(WHEN.timestamp())
CHANNEL = "Sample Lab / Lobby"
OTHER = "Toybox / Lobby"


@pytest.fixture
def history_db(tmp_path, monkeypatch):
    cfg = {"user": "u", "tenant": "t", "channels": {CHANNEL: {}, OTHER: {}}}
    monkeypatch.setattr(history, "settings", lambda home: cfg)
    notes = {"excluded": [], "suppressed": []}
    monkeypatch.setattr(history.shared, "_notes", lambda home: notes)
    path, owner, _ = history._scope(tmp_path)
    path.parent.mkdir()
    seen = []

    def infer(home, prompt, schema):
        data = json.loads(prompt.split("资料如下：\n")[-1])
        seen.append(data)
        return {
            "facts": [
                dict(
                    source=r["index"],
                    category="进展",
                    summary="整理结果 " + r["text"],
                    evidence=r["text"],
                )
                for r in data["messages"]
            ]
        }

    monkeypatch.setattr(digest, "infer_json", infer)
    with history.memory_backend.load_engine().Engine(path, owner) as e:
        yield tmp_path, e, seen, notes


def run(home, end=WHEN):
    return digest.organize(home, until=end, authorized=lambda: True)


def test_daily_scope_and_retrieval(history_db):
    home, e, seen, notes = history_db
    for i, age in enumerate([86401, 86400, 1, 0]):
        e.observe(
            str(i),
            CHANNEL + ":120",
            "Mia",
            f"电表测试{i}",
            project=CHANNEL,
            occurred=NOW - age,
        )
    e.observe(
        "other", OTHER + ":110", "Ray", "完成交付", project=OTHER, occurred=NOW - 77
    )
    e.observe(
        "hidden", "session", "Ray", "敏感信息密码", project=OTHER, occurred=NOW - 77
    )
    assert run(home) == dict(status="ok", inserted=3)
    assert [[m["text"] for m in x["messages"]] for x in seen] == [
        ["电表测试1", "电表测试2"],
        ["完成交付"],
    ]
    assert len(history.search(home, "整理结果")) == 3
    notes["excluded"] = [CHANNEL + ":120"]
    assert len(history.search(home, "整理结果")) == 1
    notes["suppressed"] = [history.shared.pm._fingerprint("完成交付")]
    assert not history.search(home, "整理结果")
    notes.update(excluded=[], suppressed=[])
    assert run(home) == dict(status="ok", inserted=0)
    assert run(home, WHEN + timedelta(hours=1)) == dict(status="ok", inserted=1)
    assert len(seen) == 3
    assert seen[-1]["messages"][0]["text"] == "电表测试3"
    assert e.one("SELECT count(*) FROM families")[0] == 0


def test_edit_delete_and_late_arrival(history_db):
    home, e, seen, _ = history_db
    e.observe("1", "one", "Mia", "计划验证", project=CHANNEL, occurred=NOW - 20)
    assert run(home)["inserted"] == 1
    e.observe("1", "one", "Mia", "取消验证", project=CHANNEL, rev=2, occurred=NOW - 20)
    assert not history.search(home, "整理结果")
    e.observe("2", "two", "Mia", "已验证", project=CHANNEL, occurred=NOW - 500)
    assert run(home, WHEN + timedelta(hours=2))["inserted"] == 2
    e.forget("1")
    assert len(history.search(home, "整理结果")) == 1
    assert len(seen) == 2


def test_retry_and_cancel(history_db, monkeypatch):
    home, e, seen, _ = history_db
    for project in [CHANNEL, OTHER]:
        e.observe(project, "one", "Mia", "已验证", project=project, occurred=NOW - 20)
    real = digest.infer_json

    def fail(home, prompt, schema):
        if OTHER in prompt:
            raise TimeoutError("private detail")
        return real(home, prompt, schema)

    monkeypatch.setattr(digest, "infer_json", fail)
    assert (
        digest.organize(home, until=WHEN, authorized=lambda: False)["status"] == "error"
    )
    assert not seen
    assert run(home) == dict(status="partial", inserted=1, failed=1)
    monkeypatch.setattr(digest, "infer_json", real)
    assert run(home) == dict(status="ok", inserted=1)
    assert len(seen) == 2


def test_no_invalid_evidence(history_db, monkeypatch):
    home, e, _, _ = history_db
    e.observe("1", "one", "Mia", "计划验证", project=CHANNEL, occurred=NOW - 20)
    monkeypatch.setattr(
        digest,
        "infer_json",
        lambda *a: {
            "facts": [
                dict(source=0, summary="已完成", category="进展", evidence="未提及")
            ]
        },
    )
    assert run(home) == dict(status="partial", inserted=0, failed=1)
    assert not history.search(home, "已完成")
