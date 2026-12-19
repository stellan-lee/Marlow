"""Exercise the installed private engine, gateway and SDKs with offline I/O."""

import asyncio
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

import pytest

from marlow_twin import config, gateway
from marlow_twin.runtime import Runtime


def _telegram_cli():
    """Entry point in a fresh process. Substitute Bot API transport only."""
    from telegram.request import HTTPXRequest

    who, mid, question = json.load(sys.stdin)
    gateway_instance = None
    start = gateway.TwinGateway.serve

    async def watch(instance):
        nonlocal gateway_instance
        gateway_instance = instance
        return await start(instance)

    async def offline(self, url, method, request_data, **kwargs):
        api = url.rsplit("/", 1)[-1]
        params = request_data.parameters
        chat = {"id": who, "type": "private"}
        message = {
            "date": int(time.time()),
            "chat": chat,
            "message_id": mid,
            "text": question,
            "from": {"id": who, "is_bot": False, "first_name": "Example"},
        }
        if api == "getMe":
            result = {"id": 789, "is_bot": True, "first_name": "Fake"}
        elif api == "getWebhookInfo":
            result = {
                "url": "",
                "has_custom_certificate": False,
                "pending_update_count": 1,
            }
        elif api == "getUpdates":
            if params.get("offset"):
                await asyncio.Event().wait()
            result = [
                {"update_id": 50, "message": message},
                {"update_id": 51, "message": message},
            ]
        elif api == "sendMessage":
            assert params["chat_id"] == who
            print("SDK-OUT " + json.dumps(params["text"]), flush=True)
            await gateway_instance.stop()
            result = {**message, "message_id": mid + 100, "text": params["text"]}
        else:
            raise AssertionError(api)
        return 200, json.dumps({"ok": True, "result": result}).encode()

    def offline_guard(event, args):
        if event == "socket.connect" or (
            event == "subprocess.Popen" and "codex" in Path(str(args[0])).name
        ):
            raise AssertionError("No network or Codex in this test")

    sys.addaudithook(offline_guard)
    HTTPXRequest.do_request = offline
    gateway.TwinGateway.serve = watch
    sys.argv = ["marlow", "gateway", "run", "-vv"]
    from marlow_cli import env_loader

    load_env = env_loader.load_marlow_dotenv
    sources = []

    def scoped_loader(**kwargs):
        sources.append(kwargs.get("project_env"))
        return load_env(**kwargs)

    env_loader.load_marlow_dotenv = scoped_loader

    from marlow_cli.main import main

    main()
    assert sources and not any(sources), "Unexpected credential discovery"
    assert "YAML_SECRET_SHOULD_NOT_BRIDGE" not in os.environ


if __name__ == "__main__":
    _telegram_cli()
    raise SystemExit


@pytest.mark.timeout(90)
def test_telegram_cold_start_gateway_round_trip(tmp_path):
    pytest.importorskip("telegram")
    pytest.importorskip("marlow_memory")
    home = tmp_path / "profile"
    settings = config.initialize(
        dict(
            version=1,
            model="model",
            owner="owner",
            guests=["pm"],
            project="trial",
            gateway={
                "platform": "telegram",
                "bot_id": "789",
                "bindings": {
                    "owner": {"user_id": "123", "chat_id": "123"},
                    "pm": {"user_id": "456", "chat_id": "456"},
                },
            },
        ),
        home,
    )
    (home / "config.yaml").write_text("YAML_SECRET_SHOULD_NOT_BRIDGE: example\n")
    # Synthetic bot. The runner also tests the real cross-process lock and
    # checks the resolved profile on every turn. No inherited user environment.
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "LANG": "C.UTF-8",
        "MARLOW_HOME": str(home),
        "MARLOW_GATEWAY_LOCK_DIR": str(tmp_path / "locks"),
        "TELEGRAM_BOT_TOKEN": "789:fake-private-token",
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
    }

    def ask(who, mid, text):
        p = subprocess.run(
            [sys.executable, str(Path(__file__).resolve())],
            env=env,
            input=json.dumps([who, mid, text]),
            text=True,
            capture_output=True,
            timeout=25,
        )
        assert p.returncode == 0, p.stderr[-2000:]
        assert "Marlow 已连接 telegram，已绑定 2 个私聊身份" in p.stderr
        answers = [
            json.loads(line[8:])
            for line in p.stdout.splitlines()
            if line.startswith("SDK-OUT ")
        ]
        assert len(answers) == 1, p.stderr[-2000:]
        assert not (home / "gateway.pid").exists()
        assert not list((tmp_path / "locks").glob("*.lock"))
        return answers[0]

    preview = ask(123, 1, "教我 单支探头独立掉线 | 保留单独告警 | 原因不允许对外透露")
    code = re.search(r"确认 ([a-f0-9]+)", preview).group(1)
    saved = ask(123, 2, "确认 " + code)
    assert "已保存" in saved
    guest = ask(456, 1, "记忆")
    assert "单支探头" not in guest and "原因不允许" not in guest
    assert "单支探头" in ask(123, 3, "记忆")
    with sqlite3.connect(settings.database) as db:
        assert db.execute(
            "SELECT actor,state,receipt,body FROM twin_turns ORDER BY seq"
        ).fetchall() == [
            ("owner", "sent", "101", None),
            ("owner", "sent", "102", None),
            ("pm", "sent", "101", None),
            ("owner", "sent", "103", None),
        ]
    logs = "\n".join(p.read_text() for p in (home / "logs").glob("*.log"))
    assert not any(
        secret in logs
        for secret in ("fake-private-token", "单支探头", "原因不允许", "确认 " + code)
    )


@pytest.mark.asyncio
async def test_durable_feishu_ws_to_private_engine_and_recovery(tmp_path, monkeypatch):
    pytest.importorskip("lark_oapi")
    pytest.importorskip("marlow_memory")
    from gateway.platforms import feishu
    from lark_oapi.ws import client as ws
    from types import SimpleNamespace

    settings = config.initialize(
        dict(
            version=1,
            model="model",
            owner="owner",
            project="trial",
            gateway={
                "platform": "feishu",
                "app_id": "cli_trial",
                "tenant_key": "tenant",
                "bindings": {"owner": {"user_id": "ou_1", "chat_id": "oc_1"}},
            },
        ),
        tmp_path,
    )
    monkeypatch.setenv("MARLOW_HOME", str(tmp_path))
    monkeypatch.setenv("FEISHU_APP_ID", "cli_trial")
    monkeypatch.setenv("FEISHU_APP_SECRET", "fake-credential")
    monkeypatch.setenv("MARLOW_GATEWAY_LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.delenv("FEISHU_DOMAIN", raising=False)
    g = gateway.TwinGateway(settings)
    loop = asyncio.get_running_loop()
    acked = asyncio.Event()
    sent = []
    packet = ws.Frame()
    packet.service = packet.SeqID = packet.LogID = 1
    packet.method = ws.FrameType.DATA.value
    for key, val in {
        "type": "event",
        "message_id": "event1",
        "trace_id": "trace",
        "sum": "1",
        "seq": "0",
    }.items():
        h = packet.headers.add()
        h.key, h.value = key, val
    packet.payload = json.dumps({
        "schema": "2.0",
        "header": {
            "tenant_key": "tenant",
            "app_id": "cli_trial",
            "event_type": "im.message.receive_v1",
        },
        "event": {
            "sender": {
                "sender_type": "user",
                "sender_id": {"open_id": "ou_1"},
                "tenant_key": "tenant",
            },
            "message": {
                "message_id": "om_trial",
                "create_time": str(int(time.time() * 1000)),
                "chat_id": "oc_1",
                "chat_type": "p2p",
                "message_type": "text",
                "content": json.dumps({
                    "text": "教我 故障已确认 | 单独告警 | 不能忽略"
                }),
            },
        },
    }).encode()

    class OfflineWS:
        first = True

        async def recv(self):
            if not self.first:
                await asyncio.Event().wait()
            self.first = False
            return packet.SerializeToString()

        async def send(self, raw):
            response = ws.Frame()
            response.ParseFromString(raw)
            if response.method == ws.FrameType.DATA.value:
                assert json.loads(response.payload)["code"] == 200
                with sqlite3.connect(settings.database) as db:
                    assert (
                        db.execute("SELECT COUNT(*) FROM twin_turns").fetchone()[0] == 1
                    )
                loop.call_soon_threadsafe(acked.set)

        async def close(self):
            return None

    async def open_ws(*args, **kwargs):
        return OfflineWS()

    def send(req):
        sent.append((req.body.receive_id, json.loads(req.body.content)["text"]))
        return SimpleNamespace(
            success=lambda: True,
            data=SimpleNamespace(chat_id="oc_1", message_id="om_out"),
        )

    # The pinned SDK handshake, message decoder, callback, ACK and shutdown
    # all run. Only the external socket and final HTTP call are substituted.
    from lark_oapi.api.im.v1.resource.message import Message

    monkeypatch.setattr(ws, "loop", ws.loop)
    monkeypatch.setattr(ws.websockets, "connect", open_ws)
    monkeypatch.setattr(
        feishu.FeishuWSClient,
        "_get_conn_url",
        lambda self: "wss://offline.invalid/?service_id=1&device_id=test",
    )
    monkeypatch.setattr(Message, "create", lambda self, req: send(req))
    task = asyncio.create_task(g.serve())
    try:
        await asyncio.wait_for(acked.wait(), 5)
        async with asyncio.timeout(5):
            while not sent:
                await asyncio.sleep(0.02)
    finally:
        await g.stop()
        assert await asyncio.wait_for(task, 5)
    assert len(sent) == 1 and sent[0][0] == "oc_1"
    code = re.search(r"确认 ([a-f0-9]+)", sent[0][1]).group(1)
    runtime = Runtime(config.load(tmp_path))
    binding = g.config.bindings[0]
    assert runtime.pending() == []
    assert "已保存" in runtime.local("确认 " + code, route=binding.route)
    assert "单独告警" in runtime.local("记忆")


@pytest.mark.asyncio
async def test_published_answer_withdrawn_during_guest_inference(tmp_path):
    """Exercise real profile routes and real memory with a controllable model."""
    pytest.importorskip("marlow_memory")
    import threading
    from unittest.mock import AsyncMock

    settings = config.initialize(
        {
            "version": 1,
            "model": "model",
            "owner": "me",
            "guests": ["pm"],
            "project": "trial",
            "gateway": {
                "platform": "feishu",
                "app_id": "cli_trial",
                "tenant_key": "org",
                "bindings": {
                    "me": {"user_id": "ou_me", "chat_id": "oc_me"},
                    "pm": {"user_id": "ou_pm", "chat_id": "oc_pm"},
                },
            },
        },
        tmp_path,
    )
    model_entered = threading.Event()
    continue_model = threading.Event()
    packets = []

    class Model:
        def complete(self, *, instructions, payload, schema):
            packets.append(payload)
            if len(packets) == 2:
                model_entered.set()
                assert continue_model.wait(5)
            return dict(
                thread="new",
                intent="review",
                query="",
                conflict=False,
                suggestion="",
                checks=[
                    dict(
                        id="1", match="applies", quote="单支故障", exception_evidence=""
                    )
                ],
            )

    def start():
        runner = gateway.TwinGateway(config.load(tmp_path))
        runner.runtime = Runtime(settings, provider=Model())
        runner.channel = AsyncMock()
        runner.channel.send.return_value = "om_receipt"
        runner._ready.set()
        return runner

    g = start()

    async def say(name, mid, text):
        await g._receive(
            gateway.Incoming(
                "org", "ou_" + name, "oc_" + name, "om_" + mid, text, int(time.time())
            )
        )
        await asyncio.gather(*g._workers)
        assert not g._draining
        chat, body, _ = g.channel.send.await_args.args
        assert chat == "oc_" + name
        return body

    async def confirm(mid, message):
        preview = await say("me", mid, message)
        code = re.search("确认 ([a-f0-9]{6})", preview)[1]
        # A second person cannot authorize someone else's private preview.
        assert "已保存" not in await say("pm", mid, "确认 " + code)
        return await say("me", mid + "_confirm", "确认 " + code)

    saved = await confirm("teach", "教我 单支故障 | PRIVATE DO | PRIVATE WHY")
    family = re.search("tw-[a-f0-9]+", saved)[0]
    assert "PUBLIC" not in await say("pm", "before", "请看单支故障")
    await confirm("approve", f"发布 {family} pm | PUBLIC | 哪支故障？")
    g = start()
    assert "PUBLIC" in await say("pm", "after", "请看单支故障")
    msg = gateway.Incoming(
        "org", "ou_pm", "oc_pm", "om_race", "新问题 另一个单支故障", int(time.time())
    )
    await g._receive(msg)
    try:
        assert await asyncio.to_thread(model_entered.wait, 3)
        await g._receive(
            gateway.Incoming(
                "org", "ou_me", "oc_me", "om_revoke", "撤回 " + family, int(time.time())
            )
        )
        async with asyncio.timeout(3):
            while not any(
                c.args[0] == "oc_me" and "撤下" in c.args[1]
                for c in g.channel.send.await_args_list
            ):
                await asyncio.sleep(0.01)
    finally:
        continue_model.set()
    await asyncio.gather(*g._workers)
    await g._receive(msg)
    assert "PUBLIC" not in await say("pm", "post", "还有单支故障")
    replies = [
        c.args[1] for c in g.channel.send.await_args_list if c.args[0] == "oc_pm"
    ]
    assert len(replies) == 3 and all("PUBLIC" not in body for body in replies[1:])
    assert len(packets) == 2 and "PRIVATE" not in str(packets) + str(replies)
    assert not g.runtime.pending()
