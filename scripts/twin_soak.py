"""Local concurrent reliability probe. Real Twin + MME, synthetic data, no network.

Run from an installed checkout: python scripts/twin_soak.py --seconds 5400
"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import statistics
from tempfile import TemporaryDirectory
import time

from marlow_twin.config import initialize
from marlow_twin.ledger import index_for
from marlow_twin.runtime import Runtime


class Deterministic:
    """Deliberately yield the model step to a concurrent edit in each round."""

    def __init__(self, during):
        self.during = during

    def complete(self, *, instructions, payload, schema):
        assert "PRIVATE" not in str(payload)
        assert len(payload["cards"]) == 1
        self.during()
        return dict(
            thread="new",
            intent="review",
            query="",
            conflict=False,
            checks=[
                dict(id="1", match="applies", quote="采集器断联", exception_evidence="")
            ],
            suggestion="",
        )


def probe(home, seconds, interval):
    settings = initialize(
        dict(
            version=1,
            owner="owner",
            project="pilot",
            model="unused",
            guests=["reader", "outsider"],
        ),
        home,
    )
    (home / "twin-index.json").write_text(
        json.dumps(
            dict(
                owner="owner",
                project="pilot",
                tenant="tenant",
                chats=["oc_test"],
                documents=[],
                path="feed.jsonl",
                mode="delta",
                format="jsonl",
            )
        ),
        encoding="utf-8",
    )
    (home / "twin-index.json").chmod(0o600)
    runtime = Runtime(settings)

    def confirm(text):
        preview = runtime.local(text)
        code = re.search("确认 ([a-f0-9]{6})", preview)
        assert code, preview
        return runtime.local("确认 " + code[1])

    result = confirm("教我 采集器断联 | PRIVATE-DO | PRIVATE-WHY")
    found = re.search("tw-[a-f0-9]+", result)
    assert found, result
    family = found[0]

    def publish():
        assert "已按预览" in confirm(
            f"发布 {family} reader | PUBLIC | 采集器是否断联？"
        )

    publish()
    index = index_for(settings)

    def ingest(i):
        with (home / "feed.jsonl").open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    dict(
                        tenant="tenant",
                        message_id="om_test",
                        chat_id="oc_test",
                        revision=i,
                        create_time=1750000000,
                        author="other",
                        text=f"PRIVATE {i}",
                    )
                )
                + "\n"
            )
        assert index.sync()["active"] == 1
        assert index.recent(1)[0].revision == i

    counts = Counter()
    elapsed = []
    start = time.monotonic()
    log = start
    i = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        while i == 0 or time.monotonic() - start < seconds:
            i += 1
            tick = time.monotonic()
            before = i % 17 == 0
            after = i % 23 == 0 and not before

            def during():
                sync = pool.submit(ingest, i)
                other = pool.submit(
                    runtime.local, "新问题 采集器断联", principal="outsider"
                )
                if before:
                    assert "已撤下" in runtime.local("撤回 " + family)
                sync.result()
                unshared = other.result()
                assert "PUBLIC" not in unshared and "PRIVATE" not in unshared

            channel = Runtime(settings, provider=Deterministic(during))
            args = ("reader", "dm", str(i), "新问题 采集器断联")
            key = channel.accept(*args)
            assert key and channel.accept(*args) is None
            if i % 13 == 0:
                channel = Runtime(settings, provider=Deterministic(during))
                assert (key, "reader", "dm") in channel.pending()
                counts["reopen"] += 1
            channel.process(key)
            if after:
                assert "已撤下" in runtime.local("撤回 " + family)
            # Exactly one worker may claim a committed reply, even after reopen.
            a, b = pool.map(channel.claim, (key, key))
            assert (a is None) ^ (b is None)
            body = a or b
            assert "PRIVATE" not in body
            assert ("PUBLIC" in body) == (not before and not after), (i, body)
            lost = i % 29 == 0
            channel.finish(key, None if lost else "received")
            assert not runtime.claim(key) and not runtime.accept(*args)
            counts["receipt_unknown"] += int(lost)
            counts[
                "revoked_in_model"
                if before
                else "revoked_in_outbox"
                if after
                else "reviewed"
            ] += 1
            if before or after:
                publish()
            elapsed.append(1000 * (time.monotonic() - tick))
            if tick - log > 60 or i == 1:
                print(
                    json.dumps(
                        dict(rounds=i, elapsed=round(tick - start, 1), **counts)
                    ),
                    flush=True,
                )
                log = tick
            time.sleep(
                max(
                    0,
                    min(
                        interval - (time.monotonic() - tick),
                        seconds - (time.monotonic() - start),
                    ),
                )
            )
    with runtime.session() as mem:
        assert mem.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not mem.db.execute("PRAGMA foreign_key_check").fetchall()
        assert not runtime.pending()
        assert (
            mem.db.execute(
                "SELECT count(*) FROM twin_turns WHERE state='unknown'"
            ).fetchone()[0]
            == counts["receipt_unknown"]
        )
    return dict(
        rounds=i,
        seconds=round(time.monotonic() - start, 2),
        median_round_ms=round(statistics.median(elapsed), 2),
        p95_round_ms=round(sorted(elapsed)[int(len(elapsed) * 0.95)], 2),
        **counts,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--interval", type=float, default=1.0)
    opt = parser.parse_args()
    if not __debug__ or opt.seconds < 1 or opt.interval < 0:
        parser.error(
            "Enable assertions and use a positive duration and nonnegative interval."
        )
    with TemporaryDirectory() as td:
        print(json.dumps(probe(Path(td), opt.seconds, opt.interval)), flush=True)
