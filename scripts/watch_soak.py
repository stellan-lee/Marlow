"""17 minute offline soak. PYTHONPATH=. python scripts/watch_soak.py on macOS or Linux."""

import asyncio
import json
import tempfile
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from marlow_twin.config import load
from marlow_twin.watch import serve, submit

start = int(time.time())
zone = next(
    z
    for z in ["Etc/GMT-8", "Etc/GMT", "Etc/GMT+8"]
    if 9 <= datetime.now(ZoneInfo(z)).hour < 19
)


class Channel:
    account = "1234"
    sent = []

    async def send(self, chat, text, token, quiet=False):
        seconds = time.time() - start
        assert chat == "439"
        row = (text.split(" · ")[0], quiet, round(seconds, 1))
        self.sent.append(row)
        print(row, flush=True)
        return str(len(self.sent))


def item(name, rev, cond, **kw):
    return dict(
        item=name,
        rev=rev,
        state=cond,
        summary="test",
        evidence="qa",
        until=start + 2400,
        **kw,
    )


async def at(sec):
    await asyncio.sleep(max(0, start + sec - time.time()))


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        f = base / "twin.json"
        f.write_text(
            json.dumps(
                dict(
                    version=1,
                    model="test",
                    project="test",
                    owner="me",
                    timezone=zone,
                    gateway=dict(
                        platform="telegram",
                        bot_id="1234",
                        bindings=dict(me=dict(chat_id="439", user_id="439")),
                    ),
                )
            )
        )
        f.chmod(0o600)
        s = load(base)

        async def launch():
            ready = asyncio.Event()
            task = asyncio.create_task(serve(s, True, Channel(), ready))
            await asyncio.wait_for(ready.wait(), 4)
            return task

        async def stop(t):
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass

        print(start, zone, flush=True)
        task = await launch()
        first = item("merge", 1, "passed")
        await submit(
            s,
            True,
            [
                first,
                item("replace", 1, "partial"),
                item("withdraw", 1, "partial"),
                item("approval", 1, "waiting", review=start + 420),
                item(
                    "deadline",
                    1,
                    "waiting",
                    window=start + 590,
                    lead=300,
                    action="confirm",
                ),
            ],
        )
        await at(40)
        await submit(s, True, [first, item("withdraw", 2, "cancelled")])
        await at(80)
        await submit(s, True, [item("replace", 2, "passed")])
        await at(190)
        await stop(task)
        await at(260)
        await submit(
            s, True, [item("merge", 2, "passed"), item("replace", 1, "partial")]
        )
        await at(335)
        task = await launch()
        await at(520)
        await submit(s, True, [item("deadline", 2, "cancelled")])
        await at(610)
        await submit(s, True, [item("merge", 3, "passed")])
        await at(715)
        await stop(task)
        task = await launch()
        await at(1040)
        await stop(task)
        print(Channel.sent, flush=True)
        assert [(n, q) for n, q, _ in Channel.sent] == [
            ("deadline", False),
            ("merge", True),
            ("replace", True),
            ("approval", True),
        ]
        assert all(
            abs(t - exp) <= 5
            for (_, _, t), exp in zip(Channel.sent, [335, 600, 680, 1020])
        )
        print("PASS", time.time() - start, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
