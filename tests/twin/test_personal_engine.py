"""Exercise the private evidence adapter against an isolated real 0.3 database."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from marlow_twin.config import initialize
from marlow_twin.memory import Memory
from marlow_twin.personal import snapshot

pytest.importorskip("marlow_memory")


@pytest.fixture
def cfg(tmp_path):
    return initialize(
        dict(version=1, owner="owner", project="pilot", model="offline"), tmp_path
    )


def test_actual_events_reopen_and_do_not_mix_with_manual_teaching(cfg):
    records = {
        "private-note-id": ("", "message", "ProjectBlue in short bullet points"),
        "sensitive-doc-handle": ("", "quote", "ProjectBlue document"),
        "summary": ("active", "model", "ProjectBlue summary"),
    }
    hits, cards, rev = snapshot(cfg, records, "ProjectBlue", "active", writable=True)
    assert set(hits) == set(records) and hits[0] == "private-note-id"
    assert cards == []
    with Memory(cfg.database, cfg.owner, cfg.project) as mem:
        before = mem.generation
        assert before > 0 and not mem.search("ProjectBlue")
        rows = mem._engine.search("ProjectBlue")
        assert {r["kind"] for r in rows} == {"message", "quote", "model"}
        for row in rows:
            assert (row["author"] == cfg.owner) == (row["kind"] == "message")
            assert not any(
                key in str(row) for key in ("private-note-id", "sensitive-doc-handle")
            )
    assert snapshot(cfg, records, "different", "active", writable=True) == ([], [], rev)
    assert snapshot(cfg, records, "ProjectBlue", "active", writable=False)[0] == hits
    with Memory(cfg.database, cfg.owner, cfg.project) as mem:
        assert mem.generation == before


def test_scope_before_top_k_and_no_cross_project_leakage(cfg):
    records = {str(i): ("wrong", "message", "门店地址") for i in range(110)}
    records.update({
        "project": ("local", "quote", "门店地址"),
        "global": ("", "model", "门店地址"),
    })
    assert set(snapshot(cfg, records, "门店地址", "local", writable=True)[0]) == {
        "global",
        "project",
    }
    assert snapshot(cfg, records, "门店地址", "other", writable=False)[0] == ["global"]
    assert (
        "project" not in snapshot(cfg, records, "门店地址", "wrong", writable=True)[0]
    )


def test_replacements_forget_and_reauthorization_use_live_evidence_only(cfg):
    record = {"doc": ("", "quote", "oldsource")}
    revised = {"doc": ("", "quote", "newsource")}
    assert snapshot(cfg, record, "", "", writable=True)[0] == []
    assert snapshot(cfg, revised, "oldsource", "", writable=False)[0] == []
    assert snapshot(cfg, {}, "oldsource", "", writable=False)[0] == []
    assert snapshot(cfg, record, "oldsource", "", writable=False)[0] == ["doc"]
    assert snapshot(cfg, revised, "newsource", "", writable=True)[0] == ["doc"]
    with Memory(cfg.database, cfg.owner, cfg.project) as mem:
        assert not mem._engine.search("oldsource")
        old_id = mem._engine.search("newsource")[0]["id"]
    snapshot(cfg, {}, "", "", writable=True)
    assert snapshot(cfg, revised, "newsource", "", writable=False)[0] == []
    assert snapshot(cfg, revised, "newsource", "", writable=True)[0] == ["doc"]
    with Memory(cfg.database, cfg.owner, cfg.project) as mem:
        assert mem._engine.event(old_id) is None
        event = mem._engine.search("newsource")[0]["id"]
        assert event != old_id
        mem._engine.forget(event)
    assert snapshot(cfg, revised, "newsource", "", writable=True)[0] == []


def test_active_approval_and_exception_across_restart_and_retraction(cfg):
    _, empty, initial = snapshot(cfg, {}, "", "", writable=True)
    assert not empty
    with Memory(cfg.database, cfg.owner, cfg.project) as mem:
        card = mem.teach(
            event="manual",
            session="chat",
            raw="凭证缺失先核对签收记录",
            when="凭证缺失",
            text="先核对签收记录",
            why="避免误判",
            unless="已核对",
            expected_generation=mem.generation,
        )
    hits, cards, rev = snapshot(cfg, {}, "签收", "", writable=False)
    assert not hits and rev != initial
    assert cards == [
        dict(when=card.when, text=card.text, why=card.why, unless=card.unless)
    ]
    assert snapshot(cfg, {}, "another", "", writable=True)[2] == rev
    with Memory(cfg.database, cfg.owner, cfg.project) as mem:
        assert mem.search("签收")
        mem.db.execute(
            "INSERT INTO twin_links VALUES(?,?,?)", (card.family, "missing", 1)
        )
    assert snapshot(cfg, {}, "", "", writable=True)[1:] == ([], initial)
    with Memory(cfg.database, cfg.owner, cfg.project) as mem:
        mem.db.execute("DELETE FROM twin_links")
        mem.pause(card.family, card.version, expected_generation=mem.generation)
    assert snapshot(cfg, {}, "", "", writable=False)[1:] == ([], initial)


def test_read_only_uninitialized_wrong_owner_and_wrong_project(cfg):
    assert snapshot(cfg, {}, "", "", writable=False)[:2] == ([], [])
    assert not cfg.database.exists()
    snapshot(cfg, {}, "", "", writable=True)
    for invalid in (
        replace(cfg, owner="wrong"),
        replace(cfg, project="wrong"),
        replace(cfg, guests=("visitor",)),
    ):
        with pytest.raises(PermissionError):
            snapshot(invalid, {}, "", "", writable=True)


def test_rollback_and_parallel_reconciliation(cfg):
    records = {"good": ("", "message", "current")}
    snapshot(cfg, records, "", "", writable=True)
    with pytest.raises(ValueError):
        snapshot(cfg, {"bad": ("", "feedback", "untrusted")}, "", "", writable=True)
    assert snapshot(cfg, records, "current", "", writable=False)[0] == ["good"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(
            pool.map(
                lambda _: snapshot(cfg, records, "current", "", writable=True), range(6)
            )
        )
    assert all(r[0] == ["good"] for r in results)
    with Memory(cfg.database, cfg.owner, cfg.project) as mem:
        assert len(mem._engine.search("current")) == 1


def test_read_only_never_changes_initialized_engine(cfg):
    before = {"one": ("", "quote", "first"), "two": ("", "quote", "second")}
    snapshot(cfg, before, "", "", writable=True)
    contents = cfg.database.read_bytes()
    changed = {"one": ("", "quote", "replaced"), "three": ("", "quote", "added")}
    assert snapshot(cfg, changed, "second", "", writable=False)[0] == []
    assert cfg.database.read_bytes() == contents
    assert snapshot(cfg, before, "second", "", writable=False)[0] == ["two"]


def test_query_errors_do_not_rollback_import_or_hide_approved_cards(cfg, monkeypatch):
    import marlow_memory

    snapshot(cfg, {}, "", "", writable=True)
    with Memory(cfg.database, cfg.owner, cfg.project) as mem:
        mem.teach(
            event="rule",
            session="chat",
            raw="凭证缺失先核对签收记录",
            when="凭证缺失",
            text="先核对签收记录",
            why="避免误判",
            expected_generation=mem.generation,
        )
    record = {"doc": ("", "quote", "readable")}
    for query in [
        '"open',
        "-negative",
        "……？！",
        "了解详情" * 128,
        "查询" * 1000,
        "a\0b",
    ]:
        assert (
            snapshot(cfg, record, query, "", writable=True)[1][0]["text"]
            == "先核对签收记录"
        )

    def invalid(*args, **kwargs):
        raise ValueError("too many search clauses")

    with monkeypatch.context() as scoped:
        scoped.setattr(marlow_memory.Engine, "search", invalid)
        matches, rules, _ = snapshot(
            cfg, {"other": ("", "quote", "new")}, "unparsable", "", writable=True
        )
        assert not matches and rules
    assert snapshot(cfg, {"other": ("", "quote", "new")}, "new", "", writable=False)[
        0
    ] == ["other"]
