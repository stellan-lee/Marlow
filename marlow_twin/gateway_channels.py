"""Dedicated text transports for the private twin gateway.

The authenticated SDK event is the boundary. No gateway slash commands,
ambient conversation history, media fetches, draft streaming or send retries.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import uuid
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Coroutine, TypeGuard


class ChannelError(ValueError):
    """Safe, operator-facing gateway error. Never attach SDK error strings."""


@dataclass(frozen=True, slots=True, repr=False)
class Incoming:
    tenant: str
    user: str
    chat: str
    message_id: str
    text: str
    sent_at: int


Receive = Callable[[Incoming], Coroutine[Any, Any, None]]
_NUMBER = r"[1-9][0-9]{0,18}"
_KEY = r"[A-Za-z0-9_-]{1,128}"


def valid(value: object, pattern: str) -> TypeGuard[str]:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def valid_ids(platform: str, user: object, chat: object) -> bool:
    if platform == "telegram":
        return valid(user, _NUMBER) and user == chat
    return valid(user, "ou_" + _KEY) and valid(chat, "oc_" + _KEY)


def _text(raw: object) -> str:
    # Never truncate a longer instruction into a valid confirmation.
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        return "/text_only"
    if len(raw) > 8000:
        return "/text_limit"
    try:
        raw.encode()
    except UnicodeEncodeError:
        return "/text_only"
    return raw


def _telegram_message(update) -> Incoming | None:
    # Deliberately exclude edited, business and channel updates and replies
    # relayed by a different bot. Do not flatten private topics together.
    return telegram_message(update.message)


def telegram_message(msg) -> Incoming | None:
    if not msg or msg.chat.type != "private":
        return None
    sender = msg.from_user
    if not sender or sender.is_bot is not False:
        return None
    if any(
        getattr(msg, attr, None)
        for attr in (
            "forward_origin",
            "sender_chat",
            "via_bot",
            "is_automatic_forward",
            "business_connection_id",
            "sender_business_bot",
            "direct_messages_topic",
            "is_topic_message",
            "message_thread_id",
            "edit_date",
        )
    ):
        return None
    user, chat, mid = str(sender.id), str(msg.chat.id), str(msg.message_id)
    if not valid_ids("telegram", user, chat) or not valid(mid, _NUMBER):
        return None
    if not msg.text and not msg.effective_attachment:
        return None
    return Incoming("", user, chat, mid, _text(msg.text), int(msg.date.timestamp()))


def _feishu_message(data, app_id: str) -> Incoming | None:
    header, event = data.header, data.event
    if not header or not event or header.event_type != "im.message.receive_v1":
        return None
    msg, sender = event.message, event.sender
    if (
        not sender
        or not sender.sender_id
        or not msg
        or msg.chat_type != "p2p"
        or msg.thread_id
    ):
        return None
    tenant = header.tenant_key
    if (
        sender.sender_type != "user"
        or header.app_id != app_id
        or not valid(tenant, _KEY)
        or sender.tenant_key != tenant
    ):
        return None
    user, chat, mid = sender.sender_id.open_id, msg.chat_id, msg.message_id
    if not valid_ids("feishu", user, chat) or not valid(mid, "om_" + _KEY):
        return None
    text = None
    if msg.message_type == "text" and not msg.mentions:
        try:
            payload = json.loads(msg.content)
        except (ValueError, TypeError, RecursionError):
            return None
        if isinstance(payload, dict):
            text = payload.get("text")
    if not valid(str(msg.create_time), r"[1-9][0-9]{12}"):
        return None
    return Incoming(tenant, user, chat, mid, _text(text), int(msg.create_time) // 1000)


class Telegram:
    """Bot API long polling. Acknowledge only the durable prefix of a batch."""

    def __init__(self, credential: str):
        from telegram import Bot

        from telegram.request import HTTPXRequest
        from gateway.platforms.base import resolve_proxy_url

        proxy = resolve_proxy_url("TELEGRAM_PROXY", target_hosts="api.telegram.org")
        self.bot = Bot(
            credential,
            request=HTTPXRequest(proxy=proxy, connection_pool_size=4),
            get_updates_request=HTTPXRequest(proxy=proxy),
        )
        self.account = credential.partition(":")[0]

    async def open(self) -> None:
        await self.bot.initialize()
        if str(self.bot.id) != self.account:
            raise ChannelError("Telegram 机器人 ID 与凭证不一致")
        if (await self.bot.get_webhook_info()).url:
            raise ChannelError("此 Telegram 机器人已有 Webhook，请改用独立的轮询机器人")

    async def listen(
        self, receive: Receive, ready: Callable, *, identify: bool
    ) -> None:
        from telegram.error import NetworkError, RetryAfter

        ready()
        offset = None
        fails = 0
        while True:
            try:
                updates = await self.bot.get_updates(
                    offset=offset, timeout=15, limit=100
                )
            except (NetworkError, RetryAfter) as exc:
                # Only poll retries are safe. Do not retry the outbound send.
                fails += 1
                if fails >= 5:
                    raise ChannelError(
                        "无法连接 Telegram，请检查机器人凭证和网络"
                    ) from None
                delay = getattr(exc, "retry_after", 2**fails)
                await asyncio.sleep(
                    delay.total_seconds() if hasattr(delay, "total_seconds") else delay
                )
                continue
            fails = 0
            for update in updates:
                incoming = _telegram_message(update)
                if incoming:
                    await receive(incoming)
                if not identify:
                    offset = update.update_id + 1
            if identify and updates:
                # Pairing must not consume unrelated messages on this bot.
                if len(updates) == 100:
                    raise ChannelError("Telegram 积压了过多未处理更新，请先核对旧服务")
                await asyncio.sleep(2)

    async def send(self, chat: str, text: str, token: str) -> str | None:
        return await self.send_text(self.bot, chat, text)

    @staticmethod
    async def send_text(bot, chat: str, text: str, *, reply_markup=None) -> str | None:
        msg = await bot.send_message(
            **({"reply_markup": reply_markup} if reply_markup is not None else {}),
            chat_id=int(chat),
            text=text,
            parse_mode=None,
            disable_web_page_preview=True,
        )
        if (
            msg.chat.type == "private"
            and str(msg.chat.id) == chat
            and valid(str(msg.message_id), _NUMBER)
        ):
            return str(msg.message_id)
        return None

    async def close(self) -> None:
        await self.bot.shutdown()


class Feishu:
    """One WS connection per gateway process, using Marlow's pinned Lark SDK."""

    _ws_ping_interval = _ws_ping_timeout = None
    _ws_reconnect_nonce = 5
    _ws_reconnect_interval = 10
    _ws_thread_loop = None
    _thread = None

    def __init__(self, account: str, secret: str):
        from gateway.platforms import feishu

        if not feishu.FEISHU_WEBSOCKET_AVAILABLE:
            raise ImportError
        self.account = account
        self._sdk = feishu
        self._secret = secret

    async def open(self) -> None:
        sdk = self._sdk
        self.client = (
            sdk.lark.Client
            .builder()
            .app_id(self.account)
            .app_secret(self._secret)
            .domain(sdk.FEISHU_DOMAIN)
            .timeout(10)
            .log_level(sdk.lark.LogLevel.CRITICAL)
            .build()
        )

    async def listen(
        self, receive: Receive, ready: Callable, *, identify: bool
    ) -> None:
        sdk = self._sdk
        loop = asyncio.get_running_loop()

        def on_message(data) -> None:
            incoming = _feishu_message(data, self.account)
            if incoming:
                # This callback runs on Lark's WS thread. Returning acknowledges
                # the packet. On timeout Lark reports failure and may redeliver.
                # The original DB operation can still complete idempotently.
                future = asyncio.run_coroutine_threadsafe(receive(incoming), loop)
                try:
                    future.result(timeout=2)
                except Exception:
                    raise RuntimeError("twin inbox unavailable") from None

        handler = (
            sdk.EventDispatcherHandler
            .builder("", "")
            .register_p2_im_message_receive_v1(on_message)
            .build()
        )
        self.ws = sdk.FeishuWSClient(
            app_id=self.account,
            app_secret=self._secret,
            event_handler=handler,
            domain=sdk.FEISHU_DOMAIN,
            log_level=sdk.lark.LogLevel.CRITICAL,
        )
        self._thread = threading.Thread(
            target=sdk._run_official_feishu_ws_client,
            args=(self.ws, self),
            name="twin-feishu",
            daemon=True,
        )
        self._thread.start()
        deadline = loop.time() + 30
        connected = False
        while self._thread.is_alive():
            if self.ws._conn is not None:
                if not connected:
                    ready()
                    connected = True
                deadline = loop.time() + 120
            elif loop.time() >= deadline:
                break
            await asyncio.sleep(1 if connected else 0.1)
        raise ChannelError("飞书长连接不可用，请检查凭证、网络和事件订阅")

    async def send(self, chat: str, text: str, token: str) -> str | None:
        adapter = self._sdk.FeishuAdapter
        body = adapter._build_create_message_body(
            receive_id=chat,
            msg_type="text",
            content=json.dumps({"text": text}, ensure_ascii=False),
            uuid_value=str(uuid.uuid5(uuid.NAMESPACE_URL, "marlow:twin:" + token)),
        )
        request = adapter._build_create_message_request("chat_id", body)
        # The SDK also obtains the tenant token synchronously on its async
        # path. Offload the whole request so that inbound ACKs stay responsive.
        im = self.client.im
        if im is None or im.v1 is None or im.v1.message is None:
            return None
        response = await asyncio.to_thread(im.v1.message.create, request)
        if response.success() and response.data and response.data.chat_id == chat:
            mid = response.data.message_id
            if valid(mid, "om_" + _KEY):
                return mid
        return None

    async def close(self) -> None:
        if self._thread:
            self.ws._auto_reconnect = False
            loop = self._ws_thread_loop
            if loop and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(loop.stop)
                except RuntimeError:
                    pass  # Socket worker already exited.
            await asyncio.to_thread(self._thread.join, 3)


@contextmanager
def _quiet_sdks():
    # The Telegram SDK debug logs include the raw token and request bodies.
    # Lark's logger has its own stdout handler and can expose signed WS URLs.
    saved = {}
    for name in (
        "telegram",
        "telegram.Bot",
        "httpx",
        "httpcore",
        "Lark",
        "urllib3.connectionpool",
        "websockets",
        "websockets.client",
    ):
        logger = logging.getLogger(name)
        saved[logger] = (logger.level, logger.disabled)
        logger.setLevel(logging.CRITICAL + 1)
        logger.disabled = True
    try:
        yield
    finally:
        for logger, (level, disabled) in saved.items():
            logger.setLevel(level)
            logger.disabled = disabled


@asynccontextmanager
async def connect(
    platform: str, account: str | None = None
) -> AsyncIterator[Telegram | Feishu]:
    from gateway.status import acquire_scoped_lock, release_scoped_lock

    if platform == "telegram":
        credential = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        actual = credential.partition(":")[0]
        if not valid(actual, _NUMBER) or not credential.partition(":")[2]:
            raise ChannelError("请检查 TELEGRAM_BOT_TOKEN")
        if os.getenv("TELEGRAM_WEBHOOK_URL"):
            raise ChannelError("此档案只支持 Telegram 长轮询")
        scope, identity = "telegram-bot-token", credential
    elif platform == "feishu":
        if os.getenv("FEISHU_CONNECTION_MODE", "").strip().lower() == "webhook":
            raise ChannelError(
                "飞书应用请启用长连接，并设置 FEISHU_CONNECTION_MODE=websocket"
            )
        actual = os.getenv("FEISHU_APP_ID", "").strip()
        credential = os.getenv("FEISHU_APP_SECRET", "").strip()
        if not valid(actual, "cli_" + _KEY) or not credential:
            raise ChannelError("请检查 FEISHU_APP_ID 和 FEISHU_APP_SECRET")
        if os.getenv("FEISHU_DOMAIN", "feishu").strip().lower() != "feishu":
            raise ChannelError("此档案仅支持飞书域名")
        scope, identity = "feishu-app-id", actual
    else:
        raise ChannelError("请选择 feishu 或 telegram")
    if account is not None and actual != account:
        raise ChannelError("机器人 ID 与凭证不一致")
    if not acquire_scoped_lock(
        scope, identity, metadata={"platform": platform, "twin": True}
    )[0]:
        raise ChannelError("另一网关正在使用同一机器人")
    try:
        with _quiet_sdks():
            try:
                channel = (
                    Telegram(credential)
                    if platform == "telegram"
                    else Feishu(actual, credential)
                )
            except ImportError:
                package = "messaging" if platform == "telegram" else "feishu"
                raise ChannelError(f"请安装 Marlow 的 {package} 扩展依赖") from None
            try:
                await channel.open()
                yield channel
            finally:
                await channel.close()
    finally:
        release_scoped_lock(scope, identity)
