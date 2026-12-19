"""Exercise the real Twin in a throwaway profile. Offline unless explicitly opted in."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from collections import Counter
from pathlib import Path

import httpx

from marlow_twin.config import initialize
from marlow_twin.provider import Responses
from marlow_twin.runtime import Runtime

FIXTURE = (
    Path(__file__).resolve().parents[1] / "tests" / "twin" / "fixtures" / "review.json"
)


class Boundary:
    """Replay human-readable, compacted checks through the real wire parser."""

    def __init__(self, material):
        self.material = material
        self.case = ""
        self.calls = 0

    def send(self, request):
        wire = json.loads(request.content)
        payload = json.loads(wire["input"][0]["content"])
        assert payload["private"] is False and not payload["can_read"]
        assert not wire["store"]
        assert "previous_response_id" not in wire
        assert all(c["why"] not in str(payload) for c in self.material["cards"])
        by_action = {row["text"]: row["id"] for row in self.material["cards"]}
        assert self.material["order"] == [
            by_action[c["action"]] for c in payload["cards"]
        ]
        assert all(
            set(c) == {"when", "unless", "action", "id"} for c in payload["cards"]
        )
        answer = dict(self.material["predictions"][self.case])
        records = {x["id"]: x for x in answer["checks"]}
        answer["checks"] = [
            records.get(
                card["id"],
                dict(
                    id=card["id"], match="irrelevant", quote="", exception_evidence=""
                ),
            )
            for card in payload["cards"]
        ]
        self.calls += 1
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "model": "replay",
                "output": [
                    {
                        "type": "message",
                        "status": "completed",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(answer, ensure_ascii=False),
                            }
                        ],
                    }
                ],
            },
        )


def setup(settings, provider, material):
    runtime = Runtime(settings, provider=provider)
    with runtime.session() as mem:
        for original in material["cards"]:
            card = dict(original)
            event = card.pop("id")
            question = card.pop("question")
            audience = (settings.identity("user"),)
            rule = mem.teach(
                raw=" | ".join(card.values()),
                **card,
                session="session",
                event=event,
                audience=audience,
                expected_generation=mem.generation,
            )
            mem.publish(
                rule.family,
                rule.version,
                summary=card["text"],
                question=question,
                audience=audience,
                expires=mem.now() + 86400,
                expected_generation=mem.generation,
            )
        return mem.generation


def run(home, *, live_model=None, cases=None):
    if not __debug__:
        raise ValueError("Assertions must be enabled")
    material = json.loads(FIXTURE.read_text(encoding="utf-8"))
    cfg = initialize(
        dict(
            version=1,
            owner="host",
            project="pilot",
            guests=["user"],
            model=live_model or "replay",
        ),
        home,
    )
    wire = Boundary(material)
    if live_model:
        if not os.getenv("MARLOW_TWIN_API_KEY"):
            raise ValueError("Set MARLOW_TWIN_API_KEY for live evaluation")
        provider = Responses(live_model, os.environ["MARLOW_TWIN_API_KEY"])
    else:
        provider = Responses(
            "replay", "offline", transport=httpx.MockTransport(wire.send)
        )
    generation = setup(cfg, provider, material)
    counts = Counter()
    disagreement = []
    for request in material["requests"][:cases]:
        route = request["id"]
        counts["cases"] += 1
        for pos, line in enumerate(request["turns"]):
            # Each turn starts from a new application object and new DB connections.
            rt = Runtime(cfg, provider=provider)
            wire.case = f"{route}-{pos}"
            token = rt.accept("user", route, str(pos), line)
            rt.process(token)
            body = rt.claim(token)
            assert body and all(c["why"] not in body for c in material["cards"])
            rt.finish(token, "synthetic-receipt")
            with rt.session() as m:
                row = m.db.execute(
                    "SELECT result,usage FROM twin_turns WHERE token=?", (token,)
                ).fetchone()
                assert m.generation == generation
                assert not m.db.execute("SELECT 1 FROM twin_previews").fetchone()
            for usage in json.loads(row["usage"]):
                counts["input_tokens"] += usage.get("input_tokens", 0)
                counts["output_tokens"] += usage.get("output_tokens", 0)
            action = row["result"]
            ids = [
                c["id"]
                for c in material["cards"]
                if (
                    (action == "ask" and c["question"] in body)
                    or (action == "reply" and c["text"] in body)
                )
            ]
            expected = material["expected"][route][pos]
            decision_ok = action == expected["decision"]
            full = decision_ok and sorted(ids) == sorted(expected["ids"])
            counts["turns"] += 1
            counts["correct_decision"] += decision_ok
            counts["correct_with_cards"] += full
            counts["follow_ups"] += int(pos > 0)
            counts["correct_follow_ups"] += int(full and pos > 0)
            if not full:
                disagreement.append(dict(example=wire.case, decision=action, cards=ids))
            if live_model and action == "unanswered":
                # Repeated authentication/network failures are not an evaluation.
                return dict(
                    mode="live", **counts, errors=disagreement, stopped="unanswered"
                )
    if not live_model:
        assert wire.calls == counts["turns"]
    return dict(
        mode="live" if live_model else "recorded", **counts, errors=disagreement
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--live-model",
        help="Opt in to paid API inference on synthetic tasks. Requires key and --cases.",
    )
    parser.add_argument(
        "--cases", type=int, help="Limit the number of separate cases, up to 36"
    )
    args = parser.parse_args()
    if (
        args.live_model
        and not args.cases
        or args.cases is not None
        and not 1 <= args.cases <= 36
    ):
        parser.error(
            "Choose --cases 1 ... 36. Each case contains one or two API requests."
        )
    with tempfile.TemporaryDirectory() as directory:
        report = run(Path(directory), live_model=args.live_model, cases=args.cases)
    print(json.dumps(report, indent=2))
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
