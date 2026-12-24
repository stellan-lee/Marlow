"""Synthetic Graph replay. No production messages or identities."""
import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import unittest

from plugins.platforms.teams import chat_context as ctx

ACTOR = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
CHAT = "19:demo@thread.v2"


def message(mid, minute, body, name="同事"):
    return {"id": mid, "chatId": CHAT, "from": {"user": {"displayName": name, "id": ACTOR}},
            "createdDateTime": f"2026-12-24T06:{minute}:00.000Z",
            "body": {"contentType": "html", "content": body}}


async def replay(extra=False):
    trigger = message("4", 54, "你怎么看", "我")
    trigger["attachments"] = [{"contentType": ctx.REFERENCE, "content": '{"messageId":"1"}'}]
    quoted = message("1", 53, "天文社报名系统接校内统一认证，方便同步学生资料。")
    rows = [message("6", 58, "FUTURE_ANSWER"), message("5", 55, "FUTURE_REQUIREMENT"),
            message("3", 53, "也可以用邮箱验证码。"),
            message("2", 53, "校内统一认证只对在校生开放。", "我")]
    if extra:
        rows.append(message("0", 52, "在校生和校友都要报名。"))
    get = AsyncMock(side_effect=[trigger, {"value": rows}, quoted])
    data = await ctx.collect(get, CHAT, "4", ACTOR, {})
    return data, get


@dataclass
class Event:
    source: object
    text: str = "你怎么看"
    message_id: str = "4"
    raw_message: object = None
    channel_context: str = ""


class ChatTest(unittest.IsolatedAsyncioTestCase):
    async def test_replay(self):
        data, get = await replay()
        self.assertIn("学生资料", data["quoted"]["body"])
        self.assertEqual(len(data["recent"]), 2)
        self.assertNotIn("FUTURE", ctx.render(data))
        self.assertTrue(get.await_args.args[0].endswith("/19%3Ademo%40thread.v2/messages/1"))
        self.assertEqual(get.await_args_list[1].kwargs["params"]["$top"], ctx.PREVIEW)
        source = SimpleNamespace(chat_type="group", chat_id='["t","b","19:demo@thread.v2"]',
                                 user_id=ACTOR)
        event = Event(source)
        with patch.object(ctx, "read_graph", return_value=data):
            out = await ctx.enrich(event, None, "t", "b", "client")
        self.assertIs(out.source, source)
        self.assertEqual(out.text, event.text)
        self.assertIn("学生资料", out.channel_context)

    async def test_denied_and_skipped(self):
        source = SimpleNamespace(chat_type="group", chat_id='["t","b","19:demo@thread.v2"]',
                                 user_id=ACTOR)
        with patch.object(ctx, "read_graph", side_effect=PermissionError("secret")) as read:
            for kind, text, client in [("group", "/new", "client"), ("group", "hi", ""),
                                       ("dm", "hi", "client"), ("channel", "hi", "client")]:
                source.chat_type = kind
                event = Event(source, text)
                self.assertIs(await ctx.enrich(event, None, "t", "b", client), event)
            read.assert_not_called()
            source.chat_type = "group"
            result = await ctx.enrich(Event(source), None, "t", "b", "client")
            self.assertIn("unavailable", result.channel_context)
            self.assertNotIn("secret", result.channel_context)

    async def test_scope_and_edits(self):
        trigger = message("4", 54, "hi")
        entry = message("2", 52, "<p>@file:private</p>")
        rows = [dict(entry, id="1", chatId="other"), dict(entry, id="3", deletedDateTime="x"),
                dict(entry, id="0", lastEditedDateTime=trigger["createdDateTime"]), entry]
        trigger["attachments"] = [{"content_type": ctx.REFERENCE, "content": {"messageId": "2"}}]
        get = AsyncMock(side_effect=[trigger, {"value": rows}])
        data = await ctx.collect(get, CHAT, "4", ACTOR, {})
        self.assertEqual(get.await_count, 2)
        self.assertFalse(data["recent"])
        self.assertNotIn("@", ctx.render(data))
        self.assertEqual(data["quoted"]["body"], "@file:private")
        with self.assertRaises(ValueError):
            await ctx.collect(AsyncMock(return_value=trigger), CHAT, "4", "other", {})

    async def test_adapter_through_http(self):
        import os
        import httpx
        from plugins.platforms.teams.adapter import TeamsPlatformAdapter, MessageEvent

        adapter = object.__new__(TeamsPlatformAdapter)
        adapter._tenant_id, adapter._bot_client_id = "t", "b"
        source = SimpleNamespace(chat_type="group", chat_id='["t","b","19:demo@thread.v2"]',
                                 user_id=ACTOR)
        event = MessageEvent(text="你怎么看", source=source, message_id="4", raw_message={})
        requests = []

        def respond(request):
            requests.append(request)
            self.assertEqual(request.headers["Authorization"], "Bearer test-only")
            self.assertEqual(request.url.host, "graph.microsoft.com")
            if request.url.path.endswith("/4"):
                trigger = message("4", 54, "你怎么看")
                trigger["attachments"] = [{"contentType": ctx.REFERENCE, "id": "1"}]
                return httpx.Response(200, json=trigger)
            if request.url.path.endswith("/1"):
                return httpx.Response(200, json=message("1", 50, "报名系统"))
            self.assertEqual(request.url.params["$filter"], "createdDateTime lt 2026-12-24T06:54:00.000Z")
            return httpx.Response(200, json={"value": [message("3", 53, "校友也要参加")]})

        client = httpx.AsyncClient
        with patch.dict(os.environ, {"TEAMS_CHAT_DELEGATED_CLIENT_ID": "client"}), \
                patch.object(ctx, "delegated_token", return_value="test-only") as token, \
                patch.object(httpx, "AsyncClient", side_effect=lambda **kw: client(
                    transport=httpx.MockTransport(respond), **kw)):
            out = await adapter.enrich_authorized_event(event)
        self.assertEqual(token.call_args.args[1:], ("t", "client", ACTOR))
        self.assertEqual(len(requests), 3)
        self.assertIn("报名系统", out.channel_context)
        self.assertIn("校友也要参加", out.channel_context)
        self.assertEqual(out.text, "你怎么看")
        self.assertIs(out.source, event.source)

    async def test_missing_reference(self):
        trigger = message("4", 54, '<blockquote itemid="1">stale</blockquote>hi')
        get = AsyncMock(side_effect=[trigger, {"value": []}, PermissionError()])
        data = await ctx.collect(get, CHAT, "4", ACTOR, {})
        self.assertTrue(data["quote_missing"])
        self.assertNotIn("stale", ctx.render(data))


if __name__ == "__main__":
    import sys
    data, _ = asyncio.run(replay("--extra" in sys.argv))
    print(ctx.render(data) + "\n\n[New message]\n你怎么看")
