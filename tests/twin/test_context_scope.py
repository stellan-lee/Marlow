"""Coverage properties for the bounded second step on larger projects."""

from dataclasses import replace

import pytest

from marlow_twin import context
from marlow_twin.memory import Card


def catalog(count=45):
    return tuple(
        Card(str(i), f"对象{i}离线", "", f"处理{i}", why="私人原因")
        for i in range(count)
    )


class Judge:
    def __init__(self, target="对象39离线"):
        self.target = target
        self.calls = []
        self.thread = "new"
        self.intent = "review"
        self.mutate = lambda x: None

    def complete(self, *, instructions, payload, schema):
        self.calls.append(payload)
        ids = payload["cards"]
        if "consider" in schema["properties"]:
            assert not payload["can_read"]
            data = dict(thread="new", consider=[], unrelated=[])
            for item in ids:
                assert set(item) == {"id", "when", "unless"}
                key = "consider" if item["when"] == self.target else "unrelated"
                data[key].append(item["id"])
            self.mutate(data)
            return data
        return dict(
            thread=self.thread,
            intent=self.intent,
            conflict=False,
            query="",
            checks=[
                dict(
                    id=c["id"],
                    match="applies",
                    quote=self.target,
                    exception_evidence="",
                )
                for c in ids
            ],
            suggestion="",
        )


@pytest.mark.parametrize("private", [False, True])
def test_large_scope_reads_every_condition_then_rechecks_selected_set(private):
    model = Judge()
    v = context.View(
        model.target, catalog(), private, read=lambda _: pytest.fail("no third request")
    )
    result = context.review(v, model.complete)
    assert len(model.calls) == 2
    first, second = model.calls
    assert len(first["cards"]) == 45 and first["cards"][-1]["when"] == "对象44离线"
    assert not second["can_read"] and len(second["cards"]) == 1
    assert ("私人原因" in str(model.calls)) == private
    assert result.kind == "reply" and len(result.checks) == 45
    assert dict(result.checks)["39"] == "applies" and result.cards[0].text == "处理39"


@pytest.mark.parametrize("mode", ["duplicate", "omitted", "invented"])
def test_bad_inventory_never_reaches_advice(mode):
    model = Judge()

    def mutate(d):
        if mode == "duplicate":
            d["consider"].append(d["unrelated"].pop())
            d["consider"][-1] = d["consider"][0]
        elif mode == "omitted":
            d["unrelated"].pop()
        else:
            d["consider"][0] = "9999"

    model.mutate = mutate
    with pytest.raises(context.Incomplete):
        context.review(context.View(model.target, catalog(), False), model.complete)
    assert len(model.calls) == 1


def test_sibling_conditions_cannot_mask_conflicting_results():
    model = Judge()
    cards = catalog() + (Card("z", model.target + "。", "", "不要处理"),)
    assert (
        context.review(context.View(model.target, cards, False), model.complete).kind
        == "handoff"
    )
    assert len(model.calls[1]["cards"]) == 2


def test_keep_exceptions_when_only_conditions_fit():
    model = Judge("对象29离线")
    cards = tuple(replace(c, text="长" * 300, unless="维修窗口") for c in catalog(31))
    d = context.review(context.View(model.target, cards, False), model.complete)
    assert d.kind == "ask" and d.cards[0].unless == "维修窗口"
    assert model.calls[0]["cards"][0]["unless"] == "维修窗口"


def test_two_steps_must_agree_on_history_and_stop():
    model = Judge()
    model.thread = "continue"
    v = context.View(model.target, catalog(), True, previous=("旧问题",))
    assert context.review(v, model.complete).kind == "clarify_task"
    model.intent = "read"
    with pytest.raises(context.Incomplete):
        context.review(v, model.complete)
    assert len(model.calls) == 4


@pytest.mark.parametrize("count, requests", [(160, 1), (161, 0)])
def test_cannot_emit_a_subset_if_still_over_capacity(count, requests):
    model = Judge()
    model.mutate = lambda data: data.update(
        consider=data["consider"] + data["unrelated"], unrelated=[]
    )
    with pytest.raises(context.Capacity):
        context.review(
            context.View(model.target, catalog(count), False), model.complete
        )
    assert len(model.calls) == requests


def test_large_project_remains_usable_after_restart(tmp_path):
    pytest.importorskip("marlow_memory")
    from marlow_twin.runtime import Runtime
    from marlow_twin.config import initialize

    cfg = initialize(
        dict(version=1, owner="owner", project="trial", guests=["g"], model="test"),
        tmp_path,
    )
    guest = cfg.identity("g")
    model = Judge()
    with Runtime(cfg).session() as mem, mem.atomic():
        for item in catalog():
            record = mem.teach(
                event="e" + item.key,
                session="s",
                raw=item.when,
                when=item.when,
                why=item.why,
                text=item.text,
                audience=[guest],
                expected_generation=mem.generation,
            )
            mem.publish(
                record.family,
                record.version,
                summary=item.text,
                question="",
                expires=mem.now() + 1200,
                audience=[guest],
                expected_generation=mem.generation,
            )
    rt = Runtime(cfg, provider=model)
    response = rt.local(model.target, principal="g", route="dm")
    assert "处理39" in response and "私人原因" not in response
    reason = Runtime(cfg).local("为什么", principal="g", route="dm")
    assert model.target in reason and "私人原因" not in reason
    assert len(model.calls) == 2


def test_no_candidate_routes_to_owner_without_a_second_call():
    model = Judge("未教过的工作")
    d = context.review(context.View(model.target, catalog(), False), model.complete)
    assert d.kind == "handoff" and len(model.calls) == 1
