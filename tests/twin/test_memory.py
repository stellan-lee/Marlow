"""Exercise a real Engine 0.3 database. All events are synthetic."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

import pytest

from marlow_twin.memory import AudienceDenied, Memory, MemoryConflict

mme = pytest.importorskip(
    "marlow_memory", reason="Private engine integration requires operator install"
)

TEACHING: dict = {
    "session": "chat-01",
    "raw": "只要签收凭证缺失就先查原单，不要相信旧的扫描件。上次我记错了箱数。",
    "when": "缺少签收凭证",
    "unless": "已有数字签名",
    "text": "调出原单并给负责同事留个私人提醒。",
    "why": "内部有一份更正说明，里面有客户电话。",
    "audience": ("reader", "reader-2"),
}


def _teach(m, event="msg-100", **changes):
    return m.teach(event=event, **{**TEACHING, "expected_generation": m.generation, **changes})


def _publish(m, c, **changes):
    args = {
        "summary": "先核对原始签收记录。",
        "question": "有数字签名吗？",
        "audience": ("reader",),
        "expires": m.now() + 120,
        "expected_generation": m.generation,
    }
    return m.publish(c.family, c.version, **{**args, **changes})


def _correct(m, c, incident, **changes):
    args = dict(**TEACHING, expected_generation=m.generation)
    args.update(session="chat-02", raw="先核对出入库记录", text="比对出入库记录")
    return m.correct(c.family, c.version, incident, **{**args, **changes})


@pytest.fixture
def path(tmp_path):
    return tmp_path / "twin.sqlite3"


@pytest.fixture
def store(path):
    with Memory(path, "owner", "pilot") as m:
        yield m


def test_owner_teaching_and_two_cases_survive_rebuild_and_restart(path):
    with Memory(path, "owner", "pilot") as m:
        c = _teach(m)
        other = _teach(m, "msg-101", session="chat-03", text="复核数量")
        assert len(m.cards()) == 2
        assert m.cards(guest="reader") == ()
    with mme.Engine(path, "owner") as raw:
        assert raw.event("msg-100")["body"] == TEACHING["raw"]
        assert {x["test"]["expected"] for x in raw.cases(c.family)} == {"advance", "skip"}
        raw.rebuild()
    with Memory(path, "owner", "pilot") as m:
        assert set(m.cards()) == {c, other}
        assert m.lookup(c.family).why == TEACHING["why"]
        assert {e["session"] for e in m.search("签收凭证")} == {"chat-01", "chat-03"}
        assert m.validate([other.key, c.key], expected_generation=m.generation) == (other, c)
        assert m.history(c.family)[0]["source"][0]["raw"] == TEACHING["raw"]
        if os.name == "posix":
            assert path.stat().st_mode & 0o077 == 0


def test_guest_projection_and_republication(store):
    owner = _publish(store, _teach(store))
    (guest,) = store.cards(guest="reader")
    assert owner.audience == ("reader",)
    assert guest.key != owner.key
    assert guest.text == "先核对原始签收记录。"
    assert (guest.when, guest.unless, guest.question) == (
        "缺少签收凭证",
        "已有数字签名",
        "有数字签名吗？",
    )
    assert not (guest.family or guest.why or guest.version or guest.corrections or guest.audience)
    payload = json.dumps(asdict(guest), ensure_ascii=False)
    for hidden in (owner.family, owner.why, owner.text, TEACHING["raw"], "reader", "chat-01"):
        assert hidden not in payload
    assert store.cards(guest="reader-2") == ()
    assert store.cards(guest="unknown") == ()
    assert store.validate([guest.key], guest="reader", expected_generation=store.generation) == (
        guest,
    )
    for key, principal in ((owner.key, "reader"), (guest.key, "reader-2"), (guest.key, None)):
        with pytest.raises(MemoryConflict):
            store.validate([key], guest=principal, expected_generation=store.generation)

    _publish(store, owner, audience=("reader-2",), question="")
    (replacement,) = store.cards(guest="reader-2")
    assert replacement.question == "" and replacement.key != guest.key
    assert store.cards(guest="reader") == ()
    store.revoke(owner.family, expected_generation=store.generation)
    assert store.lookup(owner.family).audience == ()
    assert store.cards(guest="reader-2") == ()
    assert store.lookup(owner.family).text == TEACHING["text"]


def test_guest_visibility_expires_without_a_write(path):
    clock = [2000]
    with Memory(path, "owner", "pilot", clock=lambda: clock[0]) as m:
        c = _publish(m, _teach(m), expires=2005)
        key = m.cards(guest="reader")[0].key
        token = m.generation
        clock[0] = 2005
        assert m.cards(guest="reader") == ()
        with pytest.raises(MemoryConflict):
            m.validate([key], guest="reader", expected_generation=token)
        assert m.generation == token
        assert m.lookup(c.family).audience == ()
        with pytest.raises(MemoryConflict):
            _publish(m, c, expires=clock[0])


def test_forbidden_publish_rolls_back_grants_and_preserves_earlier_one(store):
    c = _publish(store, _teach(store))
    before = store.generation
    with pytest.raises(PermissionError):
        _publish(store, c, audience=("extra",))
    assert not store.db.execute("SELECT * FROM members WHERE id='extra'").fetchone()
    assert store.generation == before
    assert store.lookup(c.family) == c


def test_prior_private_source_blocks_release_after_correction(store):
    lesson = _teach(store, audience=())
    with pytest.raises(AudienceDenied):
        _publish(store, lesson)
    corrected = _correct(store, lesson, "case-a")
    with pytest.raises(AudienceDenied):
        _publish(store, corrected)
    assert not store.cards(guest="reader")


def test_idempotent_retry_does_not_create_extra_lessons_or_corrections(store):
    token = store.generation
    c = _teach(store)
    assert _teach(store, expected_generation=token) == c
    with pytest.raises(MemoryConflict):
        _teach(store, when="伪造的解释")
    first = _correct(store, c, "case-a")
    token_after = store.generation
    assert _correct(store, c, "case-a", expected_generation=token) == first
    with pytest.raises(MemoryConflict):
        _correct(store, c, "case-a", raw="另一个解释")
    with pytest.raises(MemoryConflict):
        _correct(store, first, "case-a")
    assert store.generation == token_after
    assert first.corrections == 1 and not first.paused
    assert len(store.cards()) == 1


def test_second_correction_pauses_until_explicit_new_test(path):
    with Memory(path, "owner", "pilot") as m:
        c = _publish(m, _teach(m))
        v2 = _correct(m, c, "case-a", when="现场缺少原始签收凭证")
        assert not m.cards(guest="reader")
        assert v2.version == 2 and not v2.paused
        _publish(m, v2)
    with Memory(path, "owner", "pilot") as m:
        v3 = _correct(m, v2, "case-b", why="第二次复核")
        assert m.lookup(c.family).paused
        assert m.cards(include_paused=True) == (v3,)
        with pytest.raises(PermissionError):
            m.cards(guest="reader", include_paused=True)
        assert v3.corrections == 2
        assert not m.cards() and not m.cards(guest="reader")
        assert [r["status"] for r in m.history(c.family)] == ["retired", "retired", "active"]
        assert [r["corrections"] for r in m.history(c.family)] == [0, 1, 2]
        with pytest.raises(MemoryConflict):
            _publish(m, v3)
        with pytest.raises(MemoryConflict):
            _correct(m, v3, "case-c")
        with pytest.raises(MemoryConflict):
            m.restore(c.family, 3, example=TEACHING["raw"], expected_generation=m.generation)
        restored = m.restore(
            c.family, 3, example="另一家店的签收凭证", expected_generation=m.generation
        )
        assert not restored.paused and restored.corrections == 2
        assert m.cards() == (restored,) and not m.cards(guest="reader")
        paused = m.pause(c.family, 3, expected_generation=m.generation)
        assert paused.paused and not m.cards()
        with pytest.raises(MemoryConflict):
            m.restore(
                c.family, 3, example=" 另一家店的签收凭证  ", expected_generation=m.generation
            )


def test_forgetting_removes_all_versions_and_prevents_replay(store):
    c = _teach(store)
    fix = _correct(store, c, "case-a")
    _publish(store, fix)
    sources = store.history(c.family)[-1]["source"]
    assert len(sources) == 2
    store.forget(c.family, expected_generation=store.generation)
    assert not store.search("签收凭证") and not store.search("出入库")
    assert not store.cards() and not store.cards(guest="reader")
    assert store.history(c.family) == []
    assert not store.db.execute("SELECT * FROM twin_memory_grants").fetchall()
    for src in sources:
        erased = store.db.execute(
            "SELECT body,removed FROM events WHERE id=?", (src["event"],)
        ).fetchone()
        assert tuple(erased) == ("", 1)
    with pytest.raises(MemoryConflict):
        _teach(store)


def test_member_disable_and_acl_changes_cannot_reauthorize_implicitly(store, path):
    c = _publish(store, _teach(store))
    with mme.Engine(path, "owner") as engine:
        engine.member("reader", False)
        assert not store.cards(guest="reader")
        with pytest.raises(PermissionError):
            _publish(store, c)
        engine.member("reader")
        assert not store.cards(guest="reader")
        _publish(store, c)
        engine.set_audience("msg-100", 1, epoch=1, audience=[])
        assert not store.cards(guest="reader")
        with pytest.raises(PermissionError):
            _publish(store, c)


def test_owner_and_project_are_hard_boundaries(store, path):
    c = _publish(store, _teach(store))
    with pytest.raises(PermissionError):
        Memory(path, "wrong-owner", "pilot")
    with Memory(path, "owner", "unrelated") as other:
        assert not other.search("签收凭证")
        assert not other.cards() and not other.cards(guest="reader")
        assert not other.history(c.family)
        for op in (
            lambda: other.lookup(c.family),
            lambda: _publish(other, c),
            lambda: other.forget(c.family, expected_generation=other.generation),
            lambda: _correct(other, c, "another"),
            lambda: _teach(other),
        ):
            with pytest.raises(MemoryConflict):
                op()
    assert store.lookup(c.family) == c


@pytest.mark.parametrize("reader", ["", " owner ", "*", False, 0, "owner"])
def test_ambiguous_readers_never_fall_back_to_owner(store, reader):
    _teach(store)
    with pytest.raises((PermissionError, ValueError)):
        store.cards(guest=reader)


def test_external_withdrawal_removes_pending_answer(path, store):
    c = _publish(store, _teach(store))
    guest = store.cards(guest="reader")[0]
    old = store.generation
    with mme.Engine(path, "owner") as engine:
        engine.forget("msg-100")
    assert not store.cards() and not store.cards(guest="reader")
    assert not store.history(c.family)
    for token in (old, store.generation):
        with pytest.raises(MemoryConflict):
            store.validate([guest.key], guest="reader", expected_generation=token)


def test_external_republish_does_not_inherit_release_of_predicates(path, store):
    c = _publish(store, _teach(store))
    with mme.Engine(path, "owner") as engine:
        engine.publish(
            c.family,
            c.version,
            audience=["reader"],
            purpose="marlow.twin.review",
            project="pilot",
            summary="Published by another integration",
            expires=store.now() + 60,
            expected_generation=engine.generation,
        )
    assert not store.cards(guest="reader")
    assert store.lookup(c.family).audience == ()


def test_legacy_owner_read_and_no_implicit_guest_upgrade(path):
    learning = pytest.importorskip("marlow_memory.learning")

    with mme.Engine(path, "owner") as engine:
        engine.observe(
            "old",
            "s1",
            "owner",
            "如果没有运单，就先补交材料，除非已经签收。因为需要对账。",
            project="pilot",
            audience=["reader"],
            kind="feedback",
        )
        draft = learning.draft(engine, "old", task="review")
        pending = learning.stage(engine, draft)
        family = pending["family"]
        learning.endorse(
            engine,
            family=family,
            version=1,
            answers={"observed": "need_evidence", "changed_condition": "skip", "exception": "skip"},
        )
        engine.member("reader")
        engine.publish(
            family,
            1,
            audience=["reader"],
            purpose="review",
            project="pilot",
            summary="补齐材料",
            expires=engine.now() + 900,
            expected_generation=engine.generation,
        )

    with Memory(path, "owner", "pilot") as mem:
        (card,) = mem.cards()
        assert card.when == "没有运单" and card.unless == "已经签收"
        assert card.why == "需要对账"
        assert card.family == family and not card.audience and card.imported
        assert mem.history(family)[0]["imported"] is True
        assert not mem.cards(guest="reader")
        assert mem.history(family)[0]["source"][0]["event"] == "old"
        with pytest.raises(PermissionError):
            _publish(mem, card)
        with pytest.raises(PermissionError):
            _correct(mem, card, "incident")


def test_host_and_engine_mutations_share_transaction(store):
    store.db.execute("CREATE TABLE twin_test_receipts(item TEXT)")
    generation = store.generation
    with pytest.raises(RuntimeError), store.atomic():
        store.db.execute("INSERT INTO twin_test_receipts VALUES('seen')")
        c = _publish(store, _teach(store))
        assert store.cards(guest="reader") and c.audience
        raise RuntimeError("simulated host failure")
    assert not store.db.execute("SELECT * FROM twin_test_receipts").fetchone()
    assert not store.cards() and not store.search("签收凭证")
    assert store.generation == generation


def test_nested_failure_does_not_undo_unrelated_outer_work(store):
    with store.atomic():
        c = _teach(store)
        with pytest.raises(PermissionError):
            _publish(store, c, audience=("not-allowed",))
        assert not store.db.execute("SELECT * FROM members").fetchall()
    assert store.cards() == (c,)


def test_parallel_corrections_compete_against_one_snapshot(path, store):
    card = _teach(store)
    token = store.generation
    barrier = threading.Barrier(2, timeout=8)

    def writer(incident):
        with Memory(path, "owner", "pilot") as m:
            barrier.wait()
            try:
                return _correct(m, card, incident, expected_generation=token)
            except MemoryConflict:
                return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(writer, ["a", "b"]))
    assert sum(c is not None for c in outcomes) == 1
    assert store.lookup(card.family).corrections == 1


def test_process_crash_before_atomic_commit_leaves_no_teaching(path):
    program = """
import os, sys
from marlow_twin.memory import Memory
with Memory(sys.argv[1], 'owner', 'pilot') as m:
    with m.atomic():
        m.teach(
            event='e', session='s', raw='private', when='test', text='act', why='why',
            expected_generation=m.generation,
        )
        os._exit(43)
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(path)],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 43, result.stderr
    with Memory(path, "owner", "pilot") as mem:
        assert mem.generation == 0 and not mem.cards()
        assert not mem.search("private")


def test_unknown_database_never_used(path):
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE users(email TEXT)")
    finally:
        db.close()
    with pytest.raises(ValueError):
        Memory(path, "owner", "pilot")


def test_external_identical_republish_after_revoke_still_requires_approval(path, store):
    c = _publish(store, _teach(store))
    (guest,) = store.cards(guest="reader")
    with mme.Engine(path, "owner") as engine:
        engine.revoke(c.family)
        engine.publish(
            c.family,
            c.version,
            audience=["reader"],
            purpose="marlow.twin.review",
            project="pilot",
            summary=guest.text,
            question=guest.question,
            expires=c.expires,
            expected_generation=engine.generation,
        )
    assert not store.cards(guest="reader")
    with pytest.raises(MemoryConflict):
        store.validate([guest.key], guest="reader", expected_generation=store.generation)
    _publish(store, c, expires=c.expires)
    assert store.cards(guest="reader")[0].key != guest.key


def test_stale_versions_fail_without_journaling_new_input(store):
    c = _teach(store)
    before = store.generation
    _teach(store, "msg-200")
    for change in (
        lambda: _teach(store, "msg-300", expected_generation=before),
        lambda: _publish(store, c, expected_generation=before),
        lambda: _correct(store, c, "case", expected_generation=before),
        lambda: store.forget(c.family, expected_generation=before),
        lambda: store.pause(c.family, c.version, expected_generation=before),
        lambda: store.revoke(c.family, expected_generation=before),
        lambda: store.validate([c.key], expected_generation=before),
    ):
        with pytest.raises(MemoryConflict):
            change()
    assert len(store.cards()) == 2
    assert not store.search("出入库")
    assert not store.db.execute("SELECT 1 FROM events WHERE id='msg-300'").fetchone()


def test_newest_source_is_the_last_correction_even_if_ids_do_not_sort_by_time(store):
    card = _teach(store, event="z-last-key")
    _correct(store, card, "first-update")
    current = store.history(card.family)[-1]
    assert current["imported"] is False
    assert not card.imported
    assert [src["raw"] for src in current["source"]] == [TEACHING["raw"], "先核对出入库记录"]


def test_never_read_legacy_rule_backed_by_another_project(path, store):
    with mme.Engine(path, "owner") as raw:
        raw.observe("other", "s", "owner", "other project", project="another", kind="feedback")
        rule = mme.Rule(
            "test",
            "review",
            {"required": True},
            "revise",
            "internal only",
            "private",
            project="pilot",
        )
        raw.learn(
            "other",
            rule=rule,
            expected_generation=raw.generation,
            tests={
                "a": {
                    "task": "review",
                    "project": "pilot",
                    "context": {"required": True},
                    "expected": "revise",
                },
                "b": {
                    "task": "review",
                    "project": "pilot",
                    "context": {"required": False},
                    "expected": "skip",
                },
            },
        )
    assert not store.cards() and not store.history("test")


def test_will_not_erase_an_unrelated_replacement(path, store):
    card = _teach(store)
    with mme.Engine(path, "owner") as engine:
        engine.observe("msg-100", "s", "owner", "new document", project="another", rev=2)
        with pytest.raises(MemoryConflict):
            store.forget(card.family, expected_generation=store.generation)
        assert engine.event("msg-100")["body"] == "new document"


def test_long_literal_search_avoids_oversized_clause_expansion(store):
    raw = "".join(chr(0x4E00 + i) for i in range(100))
    _teach(store, raw=raw)
    assert store.search(raw)[0]["body"] == raw
