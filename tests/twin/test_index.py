"""Offline Feishu evidence. No account, SDK, service, or network is needed."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing

import pytest

from marlow_twin.index import FeishuIndex, IndexUnavailable
from marlow_twin.index_source import Export


def config(home, **values):
    cfg = dict(
        owner="owner",
        project="pilot",
        tenant="tk_a",
        chats=["oc_a"],
        documents=["doc_a"],
        format="jsonl",
        mode="snapshot",
        path="feed.jsonl",
    )
    cfg.update(values)
    target = home / "twin-index.json"
    target.write_text(json.dumps(cfg), encoding="utf-8")
    target.chmod(0o600)
    return FeishuIndex.load(home=home, owner="owner", project="pilot")


def dump(home, *rows, append=False):
    with (home / "feed.jsonl").open("a" if append else "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def message(key="om_a", text="网关心跳", rev=1, **kw):
    return dict(
        tenant="tk_a",
        message_id=key,
        chat_id="oc_a",
        text=text,
        revision=rev,
        create_time=1700000000,
        author="ou_a",
        **kw,
    )


def receive():
    return {
        "schema": "2.0",
        "header": {"event_type": "im.message.receive_v1", "tenant_key": "tk_a"},
        "event": {
            "sender": {
                "sender_type": "user",
                "sender_id": {"open_id": "ou_a"},
                "tenant_key": "tk_a",
            },
            "message": {
                "message_id": "om_a",
                "chat_type": "group",
                "chat_id": "oc_a",
                "message_type": "text",
                "create_time": "1700000000000",
                "content": json.dumps({"text": "网关异常，两小时前开始。"}),
            },
        },
    }


def test_events_search_then_recall_across_restarts(tmp_path, monkeypatch):
    monkeypatch.setenv("MARLOW_HOME", str(tmp_path))
    idx = config(tmp_path, mode="delta")
    dump(tmp_path, receive())
    assert idx.sync() == dict(active=1, seen=1, changed=1, ignored=0, withdrawn=0)
    (hit,) = idx.search("网关")
    assert (hit.author, hit.kind, hit.occurred) == ("ou_a", "message", 1700000000)
    assert (hit.text, hit.revision) == ("网关异常，两小时前开始。", 1700000000000)
    assert "ou_a" not in repr(hit) and hit.text not in repr(hit)
    assert hit.ref.startswith("fs_") and "om_a" not in hit.ref
    fresh = FeishuIndex.load(owner="owner", project="pilot")
    assert fresh.get(hit.ref, hit.revision) == hit
    assert fresh.sync()["seen"] == 0
    dump(
        tmp_path,
        {
            "header": {"event_type": "im.message.recalled_v1", "tenant_key": "tk_a"},
            "event": {
                "message_id": "om_a",
                "chat_id": "oc_a",
                "recall_time": "1700000400000",
            },
        },
        receive(),
        append=True,
    )
    assert not idx.current(hit.ref, hit.revision)
    assert fresh.sync() == dict(active=0, seen=2, changed=0, ignored=1, withdrawn=1)
    assert idx.search("网关") == []
    assert idx.get(hit.ref) is None
    # Late edit cannot resurrect a final withdrawal.
    dump(tmp_path, message(rev=1700000500001), append=True)
    assert idx.sync()["active"] == 0


def test_native_list_and_document(tmp_path):
    idx = config(tmp_path)
    post = {
        "title": "报警",
        "content": [
            [
                {"tag": "text", "text": "do not "},
                {"tag": "a", "href": "https://example.com", "text": "mute"},
            ]
        ],
    }
    listing = {
        "message_id": "om_b",
        "chat_id": "oc_a",
        "msg_type": "post",
        "sender": {"id": "ou_b", "sender_type": "user", "tenant_key": "tk_a"},
        "thread_id": "omt_a",
        "parent_id": "om_a",
        "body": {"content": json.dumps(post)},
        "create_time": "1700000000100",
        "update_time": "1700000011200",
        "deleted": False,
    }
    doc = {
        "tenant": "tk_a",
        "document_id": "doc_a",
        "revision_id": 19,
        "title": "Maintenance",
        "raw_content": "保留故障的红色状态",
        "create_time": 1700002100,
    }
    dump(tmp_path, receive(), listing, doc)
    assert idx.sync()["active"] == 3
    assert idx.recent(limit=1)[0].kind == "document"
    (a,) = idx.search("网关")
    (b,) = idx.search("mute")
    assert (b.revision, b.author) == (1700000011200, "ou_b")
    assert b.text == "报警\ndo not mute" and "https" not in b.text
    assert b.parent == a.ref and b.chat == a.chat and b.thread and b.thread != "omt_a"
    assert idx.search("MAINTENANCE") == idx.search("故障")
    assert idx.search("故")[0].revision == 19
    assert idx.search('"(+--:[])') == []
    assert idx.search('" OR * --- NEAR^"') == []
    with pytest.raises(IndexUnavailable):
        idx.search("故障", limit=-1)
    with pytest.raises(IndexUnavailable):
        idx.recent(limit=True)


def test_edit_conflict_and_same_revision_replay(tmp_path):
    idx = config(tmp_path, mode="delta")
    dump(tmp_path, message(), message())
    assert idx.sync()["changed"] == 1
    (old,) = idx.recent()
    dump(tmp_path, message(rev=2, text="新内容"), message(), append=True)
    assert idx.sync()["seen"] == 2
    assert idx.get(old.ref, old.revision) is None and idx.search("心跳") == []
    assert idx.get(old.ref, 2).text == "新内容"
    dump(
        tmp_path,
        message(rev=2, text="冲突"),
        message(rev=2, text="新内容"),
        append=True,
    )
    assert idx.sync()["withdrawn"] == 1
    assert not idx.current(old.ref, 2)
    assert idx.search("冲突") == idx.search("新内容") == []
    dump(tmp_path, message(rev=3, text="核准版本"), append=True)
    assert idx.sync()["changed"] == 1 and idx.current(old.ref, 3)
    assert not idx.current(old.ref, None)
    assert not idx.current(old.ref, True)


@pytest.mark.parametrize(
    ("times", "expected"),
    [
        (dict(revision="0", revision_id=12, update_time=30), 12),
        (dict(revision=0, revision_id="0", update_time="30"), 30),
        (dict(revision=None, update_time="0"), 1700000000),
        (dict(revision=0, update_time=0, create_time="1700000000123"), 1700000000123),
    ],
)
def test_revision_skips_only_missing_or_numeric_zero(tmp_path, times, expected):
    idx = config(tmp_path)
    dump(tmp_path, message() | times)
    assert idx.sync()["active"] == 1
    (row,) = idx.recent()
    assert row.revision == expected
    assert row.occurred == 1700000000


@pytest.mark.parametrize(
    "times",
    [
        dict(revision=False, update_time=9),
        dict(revision="not a number", revision_id=8),
        dict(revision=-1),
        dict(revision=0, update_time=0, create_time=0),
        dict(revision=2, create_time=False),
    ],
)
def test_malformed_revisions_never_fall_back_to_another_clock(tmp_path, times):
    idx = config(tmp_path)
    dump(tmp_path, message())
    idx.sync()
    dump(tmp_path, message() | times)
    with pytest.raises(IndexUnavailable):
        idx.sync()
    with pytest.raises(IndexUnavailable):
        idx.recent()


def test_zero_ordered_revocation_cannot_fall_back_to_creation_time(tmp_path):
    idx = config(tmp_path, mode="delta")
    dump(
        tmp_path,
        message(rev=1700000100),
        message(rev=0, update_time="0", visible=False),
        message(rev=1700000300),
    )
    assert idx.sync()["active"] == 0


def test_missing_from_complete_snapshot_retires_even_on_restore(tmp_path):
    idx = config(tmp_path)
    dump(tmp_path, message(), message(key="om_b", text="机架", rev=9))
    idx.sync()
    (first,) = idx.search("网关")
    (second,) = idx.search("机架")
    dump(tmp_path, message(key="om_b", text="旧副本", rev=8))
    report = idx.sync()
    assert report["active"] == 0 and report["withdrawn"] == 2
    assert not idx.current(first.ref, 1) and not idx.current(second.ref, 9)
    dump(tmp_path, message(), message(key="om_b", text="机架", rev=9))
    assert idx.sync()["active"] == 0
    dump(tmp_path, message(rev=2))
    assert idx.sync()["active"] == 1 and idx.current(first.ref, 2)


@pytest.mark.parametrize(
    "state",
    [
        {"visible": False},
        {"revoked": 1},
        {"deleted": "true"},
        {"project": "other"},
        {"sender_type": "app"},
        {"message_type": "image"},
        {"upper_message_id": "merged"},
    ],
)
def test_explicit_removal_or_loss_of_eligibility(tmp_path, state):
    idx = config(tmp_path, mode="delta")
    dump(tmp_path, message(), message(key="om_b"))
    idx.sync()
    dump(tmp_path, message(rev=2, **state), append=True)
    result = idx.sync()
    assert result["withdrawn"] == 1 and result["active"] == 1


def test_restrict_to_authorized_private_scope(tmp_path):
    idx = config(tmp_path)
    dump(
        tmp_path,
        message(),
        message() | {"tenant": "tk_b", "text": "secret"},
        message() | {"chat_id": "oc_b", "text": "secret"},
        {
            "document_id": "doc_b",
            "tenant": "tk_a",
            "revision": 1,
            "raw_content": "secret",
        },
    )
    assert idx.sync()["active"] == 1
    assert idx.search("secret") == []
    with pytest.raises(IndexUnavailable):
        FeishuIndex.load(owner="guest", project="pilot", home=tmp_path)
    with pytest.raises(IndexUnavailable):
        FeishuIndex.load(owner="owner", project="other", home=tmp_path)
    (old,) = idx.recent()
    new = config(tmp_path, chats=["oc_b"], documents=[])
    assert not idx.current(old.ref, old.revision)
    assert new.sync()["active"] == 1 and new.get(old.ref) is None
    assert new.search("网关") == [] and new.recent()[0].ref != old.ref


@pytest.mark.parametrize(
    "override",
    [
        {"chats": ["*"]},
        {"chats": [], "documents": []},
        {"max_age_seconds": 0},
        {"fields": {"sql": "anything"}},
        {"mode": "unsafe"},
        {"table": "messages JOIN other"},
    ],
)
def test_reject_ambiguous_configuration(tmp_path, override):
    with pytest.raises(IndexUnavailable):
        config(tmp_path, **override)


def test_missing_tenant_requires_dedicated_source(tmp_path):
    idx = config(tmp_path)
    dump(tmp_path, {"document_id": "doc_a", "revision": 1, "text": "单租户"})
    with pytest.raises(IndexUnavailable):
        idx.sync()
    scoped = config(tmp_path, tenant_scoped=True)
    assert scoped.sync()["active"] == 1
    dump(tmp_path, message() | {"tenant": "tk_b"})
    assert scoped.sync()["active"] == 0


def test_stale_config_and_source(tmp_path, monkeypatch):
    idx = config(tmp_path, max_age_seconds=300)
    dump(tmp_path, message())
    idx.sync()
    (before,) = idx.recent()
    later = time.time() + 600
    monkeypatch.setattr("marlow_twin.index.time.time", lambda: later)
    with pytest.raises(IndexUnavailable):
        idx.recent()
    assert not idx.current(before.ref, 1)
    with pytest.raises(IndexUnavailable):
        idx.sync()
    monkeypatch.undo()
    assert not idx.current(before.ref, 1)  # error cannot be hidden by resetting clock
    assert idx.sync()["active"] == 1
    (tmp_path / "twin-index.json").unlink()
    assert not idx.current(before.ref, before.revision)
    restored = config(tmp_path, max_age_seconds=300)
    assert not restored.current(before.ref, 1)
    assert restored.sync()["active"] == 1
    assert restored.current(before.ref, 1)  # still in the rechecked allowlist


def test_failure_rolls_back_and_disables_reads(tmp_path):
    idx = config(tmp_path, mode="delta")
    dump(tmp_path, message())
    idx.sync()
    (before,) = idx.recent()
    dump(tmp_path, message(rev=2, text="第二版"), append=True)
    prefix = (tmp_path / "feed.jsonl").read_bytes()
    with (tmp_path / "feed.jsonl").open("ab") as fp:
        fp.write(b'{"tenant":"tk_a","tenant":"BAD SECRET"}\n')
    with pytest.raises(IndexUnavailable) as error:
        idx.sync()
    assert "BAD SECRET" not in str(error.value)
    with pytest.raises(IndexUnavailable):
        idx.search("第二版")
    with closing(sqlite3.connect(tmp_path / "twin-feishu/index.sqlite3")) as db:
        assert db.execute("SELECT revision FROM evidence").fetchone()[0] == 1
    (tmp_path / "feed.jsonl").write_bytes(prefix)
    assert idx.sync()["seen"] == 1
    assert idx.current(before.ref, 2)
    dump(tmp_path, message(rev=1))
    with pytest.raises(IndexUnavailable):
        idx.sync()
    assert not idx.current(before.ref, 2)


def test_unstable_snapshot_invalidates_previous_generation(tmp_path, monkeypatch):
    idx = config(tmp_path)
    dump(tmp_path, message())
    idx.sync()
    (old,) = idx.recent()
    dump(tmp_path, message(rev=2))
    original = Export.rows

    def changed(*args):
        yield from original(*args)
        dump(tmp_path, message(rev=3), append=True)

    monkeypatch.setattr(Export, "rows", changed)
    with pytest.raises(IndexUnavailable):
        idx.sync()
    assert not idx.current(old.ref, old.revision)
    monkeypatch.undo()
    idx.sync()
    assert idx.current(old.ref, 3)


def test_sqlite_existing_mapping_including_live_wal(tmp_path):
    path = tmp_path / "index with #.db"
    idx = config(
        tmp_path,
        format="sqlite",
        path=path.name,
        table="legacy",
        fields={
            "tenant": "tenant_id",
            "message_id": "id",
            "text": "payload.body",
            "author": "sender_key",
            "revision": "rev",
            "deleted": "removed",
        },
    )
    with closing(sqlite3.connect(path)) as source:
        source.execute("PRAGMA journal_mode=WAL")
        source.execute(
            "CREATE TABLE legacy(tenant_id,id,chat_id,payload,sender_key,rev,removed)"
        )
        source.execute(
            "INSERT INTO legacy VALUES('tk_a','om_a','oc_a',?,'ou_b',1,0)",
            (json.dumps({"body": "冷柜温度"}),),
        )
        source.commit()
        assert idx.sync()["active"] == 1
        (hit,) = idx.search("冷柜")
        assert (hit.author, hit.revision, hit.text) == ("ou_b", 1, "冷柜温度")
        source.execute(
            "UPDATE legacy SET payload=?,rev=2", (json.dumps({"body": "仅保留温度"}),)
        )
        source.commit()
        assert not idx.current(hit.ref, 1)
        assert idx.sync()["changed"] == 1
        assert idx.get(hit.ref, 2).text == "仅保留温度"
        source.execute("UPDATE legacy SET removed=1")
        source.commit()
    before = path.read_bytes()
    assert idx.sync()["withdrawn"] == 1
    assert idx.search("温度") == []
    assert before == path.read_bytes()
    assert not list(tmp_path.glob(path.name + "-*"))


def test_sqlite_views_and_missing_mapping_rejected(tmp_path):
    path = tmp_path / "upstream"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE records(id)")
        db.execute("CREATE VIEW messages AS SELECT * FROM records")
        db.execute("INSERT INTO records VALUES(1)")
        db.commit()
    with pytest.raises(IndexUnavailable):
        config(tmp_path, path=path.name, format="sqlite").sync()
    with pytest.raises(IndexUnavailable):
        config(
            tmp_path,
            path=path.name,
            format="sqlite",
            table="records",
            fields={"text": "absent"},
        ).sync()


@pytest.mark.parametrize(
    "columns",
    [
        "unrelated",
        "tenant, chat_id, message_id, revision, payload, deleted",
        "tenant, chat_id, msg, revision, text, deleted",
        "tenant, chat_id, msg, revision, payload",
        "chat_id, msg, revision, payload, deleted",
        "tenant, msg, revision, payload, deleted",
        "tenant, chat_id, msg, payload, deleted",
    ],
)
def test_empty_sqlite_table_must_still_match_export_contract(tmp_path, columns):
    path = tmp_path / "export.db"
    idx = config(
        tmp_path,
        path=path.name,
        format="sqlite",
        fields={"message_id": "msg", "text": "payload.raw", "deleted": "deleted"},
    )
    schema = "CREATE TABLE messages(tenant, chat_id, msg, revision, payload, deleted)"
    with closing(sqlite3.connect(path)) as db:
        db.execute(schema)
        db.execute(
            "INSERT INTO messages VALUES('tk_a','oc_a','om_a',1,?,0)",
            (json.dumps({"raw": "保留原始判断"}),),
        )
        db.commit()
        assert idx.sync()["active"] == 1
        (before,) = idx.recent()
        db.execute("DROP TABLE messages")
        db.execute(f"CREATE TABLE messages({columns})")
        with pytest.raises(IndexUnavailable):
            idx.sync()
        assert not idx.current(before.ref, before.revision)
        db.execute("DROP TABLE messages")
        db.execute(schema)
        # A genuine empty snapshot now retires the original, still recoverable row.
        assert idx.sync()["withdrawn"] == 1
        assert not idx.current(before.ref, before.revision)


def test_empty_sqlite_document_export_with_explicit_single_tenant(tmp_path):
    path = tmp_path / "export.db"
    idx = config(
        tmp_path, path=path.name, format="sqlite", chats=[], tenant_scoped=True
    )
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE messages(document_id, revision_id, raw_content)")
    assert idx.sync()["active"] == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions")
def test_permissions_and_links(tmp_path):
    idx = config(tmp_path)
    dump(tmp_path, message())
    assert idx.sync()["active"] == 1
    assert (tmp_path / "twin-feishu/index.sqlite3").stat().st_mode & 0o077 == 0
    assert (tmp_path / "twin-feishu").stat().st_mode & 0o077 == 0
    cfg = tmp_path / "twin-index.json"
    cfg.chmod(0o644)
    with pytest.raises(IndexUnavailable):
        idx.sync()
    cfg.chmod(0o600)
    target = tmp_path / "feed.jsonl"
    target.rename(tmp_path / "orig")
    target.symlink_to(tmp_path / "orig")
    with pytest.raises(IndexUnavailable):
        FeishuIndex.load(home=tmp_path, owner="owner", project="pilot").sync()


def test_all_links_are_verified_under_one_source_snapshot(tmp_path):
    idx = config(tmp_path)
    dump(tmp_path, message(), message("om_b"))
    idx.sync()
    a, b = idx.recent()
    links = [(a.ref, a.revision), (b.ref, b.revision)]
    assert idx.current_many(links)
    assert not idx.current_many([*links, (a.ref, True)])
    assert not idx.current_many([(a.ref, 1), (a.ref, 2)])
    assert not idx.current_many([(a.ref, 1), ("invalid", 1)])

    def revoked_between_checks():
        yield links[0]
        dump(tmp_path, message(deleted=True), message("om_b"))
        yield links[1]

    assert not idx.current_many(revoked_between_checks())
    assert idx.sync()["active"] == 1
    assert not idx.current_many(links)


def test_long_document_snippet_preserves_offsets_and_original_characters(tmp_path):
    idx = config(tmp_path)
    body = "🍵第1部分\n" * 2000 + "网关故障 不能被隐藏" + "\n下一个条件" * 1200
    dump(
        tmp_path,
        {
            "tenant": "tk_a",
            "document_id": "doc_a",
            "revision": 9,
            "title": "on-call",
            "text": body,
        },
    )
    idx.sync()
    (doc,) = idx.search("网关故障")
    pos, text = doc.window("网关故障")
    assert pos > 8000
    assert "网关故障 不能被隐藏" in text == body[pos : pos + 180]
    assert "网关故障" in doc.excerpt("网关掉线")
    assert doc.window("on-call", 10) == (0, body[:10])
    assert doc.excerpt("") == body[:180]
    assert len(doc.excerpt("网关故障", 1200)) == 1200
    with pytest.raises(IndexUnavailable):
        doc.excerpt("", 0)


def test_inspect_reads_schema_not_records_and_suggestions_roundtrip(tmp_path):
    from marlow_twin.index import inspect_sqlite

    path = tmp_path / "feed.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE messages(tenant_id,open_chat_id,msg_id,body_text,sender_open_id,rev,is_deleted);
            INSERT INTO messages VALUES('tk_a','oc_a','om_a','SecretText','ou_a',1,0);
            CREATE TABLE docs(doc_token,tenant_key,raw_content,revision_id);
            CREATE TABLE ambiguous(id,is_deleted,is_recalled);
            CREATE VIEW v AS SELECT * FROM messages;
            CREATE VIRTUAL TABLE f USING fts5(secret_words);
        """)
    entries = set(tmp_path.iterdir())
    suggestion = inspect_sqlite(path)
    assert set(tmp_path.iterdir()) == entries
    assert suggestion["skipped"] >= 2
    tables = {t["table"]: t for t in suggestion["tables"]}
    assert set(tables) == {"messages", "docs", "ambiguous"}
    assert not tables["messages"]["missing"] and not tables["docs"]["missing"]
    assert {"ambiguous:deleted", "tenant", "message_id|document_id"} <= set(
        tables["ambiguous"]["missing"]
    )
    assert "SecretText" not in repr(suggestion) and "tk_a" not in repr(suggestion)
    idx = config(
        tmp_path, path=path.name, format="sqlite", fields=tables["messages"]["fields"]
    )
    assert idx.sync()["active"] == 1
    assert idx.recent()[0].text == "SecretText"


def test_inspect_fails_when_schema_not_stable_or_path_unknown(tmp_path):
    from marlow_twin.index import inspect_sqlite

    path = tmp_path / "live.db"
    with pytest.raises(IndexUnavailable):
        inspect_sqlite(path)
    assert not path.exists()
    with pytest.raises(IndexUnavailable):
        inspect_sqlite("https://example.test/forbidden")
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE t (text)")
        db.commit()
        with pytest.raises(IndexUnavailable):
            inspect_sqlite(path)
    assert inspect_sqlite(path)["tables"][0]["table"] == "t"


def test_unversioned_revocation_needs_no_sender_or_previous_body(tmp_path):
    idx = config(
        tmp_path, mode="delta", fields={"text": "payload.raw", "author": "details.name"}
    )
    raw = {"tenant": "tk_a", "message_id": "om_a", "chat_id": "oc_a"}
    dump(
        tmp_path,
        raw | {"revision": 3, "payload": {"raw": "保留"}, "details": {"name": "user"}},
    )
    assert idx.sync()["active"] == 1
    dump(tmp_path, raw | {"visible": False}, append=True)
    assert idx.sync()["withdrawn"] == 1
    dump(
        tmp_path,
        raw | {"revision": 4, "payload": {"raw": "迟到"}, "details": {"name": "user"}},
        append=True,
    )
    assert not idx.sync()["active"]


@pytest.mark.parametrize("bad", ["\x1b[2J", "\u202e", "\u2066", "\x00"])
def test_unsafe_control_text_never_reaches_a_confirmation(tmp_path, bad):
    idx = config(tmp_path)
    dump(tmp_path, message(text="not a valid confirmation " + bad))
    with pytest.raises(IndexUnavailable):
        idx.sync()


def test_same_source_two_profiles_enforce_local_references(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    dump(tmp_path, message())
    left, right = [config(root, path=str(tmp_path / "feed.jsonl")) for root in (a, b)]
    left.sync()
    right.sync()
    (entry,) = left.recent()
    assert right.get(entry.ref) is None
    assert right.recent()[0].ref != entry.ref


@pytest.mark.parametrize("mode", ["snapshot", "delta"])
def test_scope_edits_preserve_unaffected_links_and_revoke_others(tmp_path, mode):
    idx = config(tmp_path, mode=mode, chats=["oc_a", "oc_b"])
    dump(tmp_path, message(), message("om_b", text="投资资料") | {"chat_id": "oc_b"})
    idx.sync()
    (a,) = idx.search("网关")
    (b,) = idx.search("投资")
    links = [(a.ref, 1), (b.ref, 1)]
    assert idx.valid_links(links) == set(links)
    changed = config(tmp_path, mode=mode, chats=["oc_a"])
    with pytest.raises(IndexUnavailable):
        changed.valid_links(links)
    assert changed.sync()["withdrawn"] == 1
    assert changed.valid_links(links) == {links[0]}
    back = config(tmp_path, mode=mode, chats=["oc_b", "oc_a"])
    back.sync()
    assert back.valid_links(links) == {links[0]}  # a fresh revision is required
    dump(
        tmp_path,
        message("om_b", text="新投资资料", rev=2) | {"chat_id": "oc_b"},
        append=True,
    )
    back.sync()
    assert back.current(b.ref, 2)
    assert back.valid_links(links) == {links[0]}


def test_damaged_sqlite_log_cannot_hide_a_withdrawal(tmp_path):
    original = tmp_path / "original"
    export = tmp_path / "feed.db"
    idx = config(tmp_path, path=export.name, format="sqlite")
    with closing(sqlite3.connect(original)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(
            "CREATE TABLE messages(tenant,chat_id,message_id,revision,text,deleted)"
        )
        db.execute("INSERT INTO messages VALUES('tk_a','oc_a','om_a',1,'旧版',0)")
        db.commit()
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        export.write_bytes(original.read_bytes())
        idx.sync()
        (item,) = idx.recent()
        db.execute("UPDATE messages SET deleted=1")
        db.commit()
        (tmp_path / "feed.db-wal").write_bytes(
            (tmp_path / "original-wal").read_bytes()[:-1]
        )
    with pytest.raises(IndexUnavailable):
        idx.sync()
    assert not idx.current(item.ref, item.revision)
    assert not list((tmp_path / "twin-feishu").glob(".snapshot-*"))
