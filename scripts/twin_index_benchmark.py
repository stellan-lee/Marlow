"""Measure a 100,000-row synthetic export in a fresh, isolated directory.

With an installed checkout run python scripts/twin_index_benchmark.py jsonl
or python scripts/twin_index_benchmark.py sqlite. No model or account required.
"""

import argparse
import json
from pathlib import Path
import sqlite3
import statistics
import tempfile
import time

from marlow_twin.index import FeishuIndex, IndexUnavailable


def log(**kwargs):
    print(json.dumps(kwargs), flush=True)


def row(i, rev=1):
    return dict(
        tenant="untrusted" if i % 10 == 0 else "team",
        chat_id="external" if i % 10 == 1 else "room",
        message_id=f"om_{i}",
        revision=rev,
        create_time=1788000000 + i,
        text=f"主题{i % 124} 门店巡查 设备失去连接时应核对链路。现场样本 R{rev}IDX{i:07d}，基于实测读数更新。",
    )


def dump(f, o):
    f.write(json.dumps(o, ensure_ascii=False) + "\n")


def bench(fmt):
    with tempfile.TemporaryDirectory() as name:
        home = Path(name)
        cfg = home / "twin-index.json"
        src = home / "export"
        cfg.write_text(
            json.dumps(
                dict(
                    owner="owner",
                    project="pilot",
                    tenant="team",
                    path="export",
                    format=fmt,
                    mode="delta" if fmt == "jsonl" else "snapshot",
                    chats=["room"],
                )
            )
        )
        cfg.chmod(0o600)
        if fmt == "jsonl":
            with src.open("w") as f:
                for i in range(100000):
                    dump(f, row(i))
        else:
            db = sqlite3.connect(src)
            db.execute(
                "create table messages(tenant text,chat_id text,message_id text primary key,revision int,create_time int,text text)"
            )
            db.executemany(
                "INSERT INTO messages VALUES (?,?,?,?,?,?)",
                (tuple(row(i).values()) for i in range(100000)),
            )
            db.commit()
            db.close()
        src.chmod(0o600)
        idx = FeishuIndex.load(owner="owner", project="pilot", home=home)
        t = time.monotonic()
        result = idx.sync()
        assert result["active"] == 80000, result
        log(fmt=fmt, stage="initial", **result, seconds=time.monotonic() - t)
        t = time.monotonic()
        reuse = idx.sync()
        assert reuse["seen"] == 0
        log(fmt=fmt, stage="unchanged", seconds=time.monotonic() - t)
        elapsed = []
        for i in range(0, 100000, 373):
            t = time.monotonic_ns()
            hits = idx.search(f"R1IDX{i:07d}")
            elapsed.append((time.monotonic_ns() - t) / 1000000)
            assert len(hits) == (i % 10 >= 2), (i, len(hits))
        log(
            fmt=fmt,
            stage="search",
            queries=len(elapsed),
            median_ms=statistics.median(elapsed),
            p95_ms=sorted(elapsed)[int(len(elapsed) * 0.95)],
        )
        if fmt == "jsonl":
            with src.open("a") as f:
                for i in range(2000):
                    if i < 1000:
                        dump(f, row(i, 2))
                    else:
                        dump(f, {**row(i, 2), "deleted": True})
        else:
            db = sqlite3.connect(src)
            db.executemany(
                "UPDATE messages SET revision=2,text=? WHERE message_id=?",
                ((row(i, 2)["text"], f"om_{i}") for i in range(1000)),
            )
            db.executemany(
                "DELETE FROM messages WHERE message_id=?",
                ((f"om_{i}",) for i in range(1000, 2000)),
            )
            db.commit()
            db.close()
        try:
            idx.search("R1IDX0000002")
        except IndexUnavailable:
            pass
        else:
            raise AssertionError("old index still reachable")
        start = time.monotonic()
        stats = idx.sync()
        log(fmt=fmt, stage="refresh", **stats, seconds=time.monotonic() - start)
        assert (
            stats["active"] == 79200
            and stats["withdrawn"] == 800
            and stats["changed"] == 800
        )
        for i in range(2000):
            assert not idx.search(f"R1IDX{i:07d}")
            if i < 1000:
                assert len(idx.search(f"R2IDX{i:07d}")) == (i % 10 >= 2)
        from contextlib import closing

        with closing(sqlite3.connect(home / "twin-feishu" / "index.sqlite3")) as state:
            assert state.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert state.execute("SELECT count(*) FROM words").fetchone()[0] == 79200
        log(fmt=fmt, stage="verified", post_change_lookups=3000)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("format", choices=("jsonl", "sqlite"))
    if not __debug__:
        parser.error("Assertions must be enabled.")
    bench(parser.parse_args().format)
