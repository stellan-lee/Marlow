"""Real engine and host with a synthetic export and a traced model boundary."""

import json
import re

import pytest

from marlow_twin.feed import synchronize as _sync
from marlow_twin.config import initialize
from marlow_twin.index import IndexUnavailable
from marlow_twin.runtime import Runtime

pytest.importorskip("marlow_memory", reason="Requires the private engine")

_SENTENCE = "门店的网关中断时先查网关，整组停更只能说明暂时收不到数据。"
_BODY = (
    "DO-NOT-SEND-PREFIX"
    + "背景" * 800
    + _SENTENCE
    + "补充" * 800
    + "DO-NOT-SEND-SUFFIX"
)
_PROPOSAL = dict(
    when="网关中断", unless="", text="先查网关", why="整组停更只能说明暂时收不到数据"
)


class TraceProvider:
    def __init__(self):
        self.calls = []
        self.hook = None

    def complete(self, **kwargs):
        self.calls.append(kwargs)
        if self.hook:
            self.hook()
        return _PROPOSAL


@pytest.fixture
def trial(tmp_path):
    cfg = initialize(
        dict(
            version=1, owner="owner", project="pilot", model="test", guests=["reader"]
        ),
        tmp_path,
    )
    path = tmp_path / "twin-index.json"
    path.write_text(
        json.dumps(
            dict(
                owner="owner",
                project="pilot",
                tenant="t",
                documents=["d"],
                path="docs",
                format="jsonl",
                mode="snapshot",
            )
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    source = tmp_path / "docs"
    source.write_text(
        json.dumps(
            dict(
                tenant="t",
                document_id="d",
                revision_id=3,
                raw_content=_BODY,
            )
        ),
        encoding="utf-8",
    )
    rt = Runtime(cfg, provider=TraceProvider())
    assert _sync(rt, False)["active"] == 1
    return rt, source


def _confirm(message):
    code = re.search(r"确认 [0-9a-f]{6}", message)
    assert code
    return code[0]


def _extract(rt):
    found = rt.local("飞书 网关")
    command = re.search(r"提炼 fs_[a-f0-9]+ (\d+)", found)
    assert command
    offset = int(command[1])
    assert offset > 1200
    preview = rt.local(command[0])
    excerpt = _BODY[offset : offset + 1200]
    assert excerpt in preview and _SENTENCE in excerpt and "DO-NOT-SEND" not in preview
    return _confirm(preview), excerpt


def test_two_confirmations_private_receipt_reopen_and_upstream_edit(trial):
    rt, source = trial
    assert _SENTENCE not in rt.local("飞书 网关", principal="reader")
    confirm, excerpt = _extract(rt)
    assert rt.provider.calls == []
    assert _SENTENCE not in rt.local(confirm, principal="reader")
    assert rt.provider.calls == []
    lesson = rt.local(confirm)
    assert len(rt.provider.calls) == 1
    assert rt.provider.calls[0]["payload"] == {"source": excerpt}
    assert "DO-NOT-SEND" not in str(rt.provider.calls)
    with rt.session() as mem:
        assert not mem.cards()
    rt.local(_confirm(lesson))
    reopened = Runtime(rt.settings, provider=TraceProvider())
    with reopened.session() as mem:
        (card,) = mem.cards()
        assert card.text == _PROPOSAL["text"]
        assert not mem.cards(guest=rt.settings.identity("reader"))
    assert "不能发布" in reopened.local(f"发布 {card.family} reader | 先查网关")
    source.write_text("malformed", encoding="utf-8")
    with pytest.raises(IndexUnavailable):
        _sync(reopened, False)
    assert _SENTENCE not in reopened.local("飞书 网关")
    with reopened.session() as mem:
        assert len(mem.cards()) == 1  # a transient source failure cannot erase a lesson
    source.write_text(
        json.dumps(
            dict(
                tenant="t",
                document_id="d",
                revision_id=4,
                raw_content="上游已补充排除条件",
            )
        ),
        encoding="utf-8",
    )
    assert _sync(reopened, False)["lessons_withdrawn"] == 1
    assert _sync(reopened, False)["lessons_withdrawn"] == 0
    with reopened.session() as mem:
        assert not mem.cards()
        assert not mem.search("先查网关")
    assert reopened.provider and reopened.provider.calls == []


@pytest.mark.parametrize("stage", ["before", "during", "after"])
def test_recall_invalidates_an_in_flight_decision(trial, stage):
    rt, source = trial
    confirm, _ = _extract(rt)

    def recall():
        source.write_text(
            json.dumps(dict(tenant="t", document_id="d", deleted=True)),
            encoding="utf-8",
        )
        _sync(rt, False)

    if stage == "before":
        recall()
    if stage == "during":
        rt.provider.hook = recall
    preview = rt.local(confirm)
    if stage == "after":
        recall()
        rt.local(_confirm(preview))
    else:
        assert "确认 " not in preview
    assert len(rt.provider.calls) == (0 if stage == "before" else 1)
    with rt.session() as mem:
        assert not mem.cards()
    assert _SENTENCE not in rt.local("飞书 网关")


@pytest.mark.parametrize("seconds", [1, -1, 59, 86401, 60.5, "300", True, None])
def test_gateway_refresh_rejects_unbounded_or_ambiguous_interval(tmp_path, seconds):
    with pytest.raises(ValueError, match="sync_seconds"):
        initialize(
            dict(
                version=1, owner="me", project="test", model="x", sync_seconds=seconds
            ),
            tmp_path,
        )


@pytest.mark.asyncio
async def test_refresh_retries_local_failure_and_exits_on_stop(
    trial, monkeypatch, caplog
):
    import asyncio
    from marlow_twin import feed

    rt, path = trial
    cfg = rt.settings.home / "twin.json"
    data = json.loads(cfg.read_text())
    data["sync_seconds"] = 60
    cfg.write_text(json.dumps(data))
    from marlow_twin.config import load

    rt = Runtime(load(rt.settings.home), provider=TraceProvider())
    stop = asyncio.Event()
    attempts = []
    wait_for = asyncio.wait_for

    async def tick(awaitable, timeout):
        attempts.append(timeout)
        if len(attempts) == 1:
            awaitable.close()
            path.write_text(
                json.dumps(
                    dict(
                        tenant="t",
                        document_id="d",
                        revision_id=4,
                        raw_content="上游更新",
                    )
                )
            )
            raise TimeoutError
        stop.set()
        return await wait_for(awaitable, timeout=1)

    monkeypatch.setattr(feed.asyncio, "wait_for", tick)
    path.write_text("PRIVATE-malformed")
    await feed.refresh(rt, stop)
    assert attempts == [60, 60]
    assert "refresh unavailable" in caplog.text
    assert "PRIVATE" not in caplog.text
    assert not rt.provider.calls
    assert "上游更新" in rt.local("飞书 更新")
    await feed.refresh(rt, stop)
    assert len(attempts) == 2
