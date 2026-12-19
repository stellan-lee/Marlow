"""An exclusive Marlow gateway profile for the digital twin."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import sys
from collections import deque
from contextlib import nullcontext
from dataclasses import dataclass

from .config import Settings, digest
from .gateway_channels import (
    ChannelError,
    Incoming,
    _KEY,
    _NUMBER,
    connect,
    valid,
    valid_ids,
)

log = logging.getLogger("gateway.twin")
_LINK = "/marlow_link "


@dataclass(frozen=True, slots=True, repr=False)
class Binding:
    principal: str
    user: str
    chat: str
    route: str


@dataclass(frozen=True, slots=True, repr=False)
class GatewaySettings:
    platform: str
    account: str
    tenant: str
    bindings: tuple[Binding, ...]


def parse_gateway(settings: Settings) -> GatewaySettings:
    """Validate operator-owned route bindings. No usernames, wildcards or DMs by default."""
    data = settings.gateway
    platform = data.get("platform")
    if platform == "feishu":
        fields = {"app_id", "tenant_key"}
        account, tenant = data.get("app_id"), data.get("tenant_key")
        if not valid(account, "cli_" + _KEY) or not valid(tenant, _KEY):
            raise ChannelError("请核对 gateway.app_id 和 gateway.tenant_key")
    elif platform == "telegram":
        fields = {"bot_id"}
        account, tenant = data.get("bot_id"), ""
        if not valid(account, _NUMBER):
            raise ChannelError("gateway.bot_id 必须是数字字符串")
    else:
        raise ChannelError("请先为本档案配置 gateway.platform，选择 feishu 或 telegram")
    addresses = data.get("bindings")
    if (
        set(data) != fields | {"platform", "bindings"}
        or not isinstance(addresses, dict)
        or settings.owner not in addresses
        or set(addresses) - {settings.owner, *settings.guests}
    ):
        raise ChannelError("请核对 gateway 字段并绑定本人和已授权成员")
    bindings = []
    for principal, value in addresses.items():
        if not isinstance(value, dict) or set(value) != {"user_id", "chat_id"}:
            raise ChannelError("每个绑定只能包含 user_id 和 chat_id")
        user, chat = value["user_id"], value["chat_id"]
        if not valid_ids(platform, user, chat) or user == account:
            raise ChannelError("请核对机器人私聊的用户和会话 ID")
        if any(entry.user == user or entry.chat == chat for entry in bindings):
            raise ChannelError("每位成员需要独立的用户和私聊 ID")
        route = digest(
            "dm-v1",
            settings.owner,
            settings.project,
            platform,
            account,
            tenant,
            principal,
            user,
            chat,
        )
        bindings.append(Binding(principal, user, chat, route))
    return GatewaySettings(platform, account, tenant, tuple(bindings))


async def _listen(
    channel, receive, ready, stop: asyncio.Event, *, identify=False
) -> None:
    """The gateway must exit if its only transport exits, including during startup."""
    polling = asyncio.create_task(channel.listen(receive, ready, identify=identify))
    waiter = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait((polling, waiter), return_when=asyncio.FIRST_COMPLETED)
        if polling.done():
            await polling
            raise ChannelError("私聊连接已结束")
    finally:
        polling.cancel()
        waiter.cancel()
        await asyncio.gather(polling, waiter, return_exceptions=True)


async def discover(platform: str, *, timeout: float = 120) -> dict:
    """Show the first matching private address locally. No grants or replies."""
    from gateway.status import get_running_pid

    if get_running_pid(cleanup_stale=False) not in (None, os.getpid()):
        raise ChannelError("此档案已运行网关，请先停机再核对身份")
    done = asyncio.Event()
    challenge = _LINK + secrets.token_hex(8)
    result = {}

    def ready() -> None:
        print(
            f"请让待核对的人在机器人的一对一私聊中发送以下整行文字\n{challenge}",
            file=sys.stderr,
            flush=True,
        )

    async def capture(msg: Incoming) -> None:
        if done.is_set() or not secrets.compare_digest(
            msg.text.encode(), challenge.encode()
        ):
            return
        result.update(
            platform=platform, binding={"user_id": msg.user, "chat_id": msg.chat}
        )
        if platform == "telegram":
            result.update(bot_id=channel.account)
        else:
            result.update(app_id=channel.account, tenant_key=msg.tenant)
        done.set()

    try:
        async with asyncio.timeout(timeout), connect(platform) as channel:
            await _listen(channel, capture, ready, done, identify=True)
    except ChannelError:
        raise
    except TimeoutError:
        raise ChannelError("核对超时，未保存身份") from None
    except Exception:
        raise ChannelError("无法核对身份，请检查机器人设置和网络") from None
    return result


def delivery_text(platform: str, text: str) -> str:
    """Produce one sealed text or an actionable, non-sensitive explanation.

    Runtime applies this before commit. Check again at hand-off so an older
    unclaimed message is never split, rendered as markup or silently rewritten.
    """
    if (
        not text.strip()
        or "\x00" in text
        or len(text.encode("utf-16-le")) > 8192
        or (platform == "feishu" and len(text.encode()) > 8000)
    ):
        return "这次内容无法完整显示，请缩短文字或只问一个问题。"
    if platform == "feishu" and re.search(
        r"(?i)[a-z][a-z0-9+.-]{0,15}://|www\.|<\s*at\b", text
    ):
        return "为防止链接预览或提及他人，请移除网址和 @ 标签，或在本机查看。"
    return text


class TwinGateway:
    """Reuse the existing Marlow process supervisor. Never start the agent runner."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.config = parse_gateway(settings)
        # An SDK can deliver a backlog after linking a previously used bot.
        # A new route grant does not authorize those historical messages.
        info = (settings.home / "twin.json").stat()
        self._not_before = int(max(info.st_mtime, info.st_ctime))
        self._bindings = {(b.user, b.chat): b for b in self.config.bindings}
        self._running = False
        self._draining = False
        self.restart_requested = False
        self._stop = asyncio.Event()
        self._ready = asyncio.Event()
        # Leave a slot for the owner to revoke a release even when all
        # guest inference slots are busy. One owner queue runs serially.
        self._guest_slots = asyncio.Semaphore(3)
        self._lanes: dict[Binding, deque[str]] = {}
        self._workers: set[asyncio.Task] = set()
        self._admit = asyncio.Lock()
        self._overflow: set[Binding] = set()

    def _shutdown(self) -> None:
        self._draining = True
        self._stop.set()
        self._ready.set()

    async def stop(self) -> None:
        self._shutdown()

    def request_restart(self, **_) -> None:
        self.restart_requested = True
        self._shutdown()

    def _current(self) -> bool:
        if self._draining:
            return False
        try:
            if self.settings.current():
                return True
        except Exception:
            pass
        log.warning(
            "Twin settings changed or unavailable. Stopping before further delivery."
        )
        self._shutdown()
        return False

    def _status(self, state: str, reason=None) -> None:
        from gateway.status import write_runtime_status

        write_runtime_status(
            gateway_state=state,
            exit_reason=reason,
            restart_requested=self.restart_requested,
            active_agents=0,
            platform=self.config.platform,
            platform_state="connected" if state == "running" else state,
            error_code="twin_unavailable" if reason else None,
            error_message=reason,
        )

    async def _receive(self, msg: Incoming) -> None:
        binding = self._bindings.get((msg.user, msg.chat))
        if (
            not binding
            or msg.tenant != self.config.tenant
            or msg.sent_at < self._not_before
            or msg.text.startswith(_LINK)
        ):
            return
        await self._ready.wait()
        async with self._admit:
            if not self._current():
                raise ChannelError("私聊绑定已失效")
            from .memory import MemoryConflict

            try:
                token = await asyncio.to_thread(
                    self.runtime.accept,
                    binding.principal,
                    binding.route,
                    msg.message_id,
                    msg.text,
                )
            except MemoryConflict:
                log.warning("Duplicate message ID with different content ignored.")
                return
            if token:
                self._enqueue(binding, token)

    def _enqueue(self, binding: Binding, token: str) -> None:
        # Never queue bodies. The inbox is durable before the transport ACK.
        if binding in self._lanes:
            if len(self._lanes[binding]) >= 64 or binding in self._overflow:
                self._overflow.add(binding)
            else:
                self._lanes[binding].append(token)
            return
        self._lanes[binding] = deque([token])
        worker = asyncio.create_task(self._work(binding))
        self._workers.add(worker)
        worker.add_done_callback(self._workers.discard)

    async def _work(self, binding: Binding) -> None:
        queue = self._lanes[binding]
        slots = (
            nullcontext()
            if binding.principal == self.settings.owner
            else self._guest_slots
        )
        try:
            while queue and not self._draining:
                async with slots:
                    await self._process(binding, queue[0])
                    queue.popleft()
                if not queue and binding in self._overflow and self._current():
                    # Burst tokens already committed to the inbox need no
                    # unbounded RAM queue or transport restart. Refill in order.
                    async with self._admit:
                        self._overflow.remove(binding)
                        for token, principal, route in await asyncio.to_thread(
                            self.runtime.pending
                        ):
                            if (principal, route) == (binding.principal, binding.route):
                                self._enqueue(binding, token)
        except Exception:
            # Never log an exception containing a transient SDK body or token.
            log.error(
                "Twin inbox worker failed. Consult the local delivery state before restart."
            )
            self.failed = True
            self._shutdown()
        finally:
            del self._lanes[binding]

    async def _process(self, binding: Binding, token: str) -> None:
        if not self._current():
            return
        await asyncio.to_thread(self.runtime.process, token)
        if not self._current():
            return
        body = await asyncio.to_thread(self.runtime.claim, token)
        if body is None:
            return
        receipt = None
        try:
            if self._current() and delivery_text(self.config.platform, body) == body:
                async with asyncio.timeout(25):
                    receipt = await self.channel.send(binding.chat, body, token)
        except Exception:
            pass
        finally:
            await asyncio.to_thread(self.runtime.finish, token, receipt)
        if not receipt:
            log.warning("Twin delivery unconfirmed. No automatic retry.")

    async def _run(self) -> None:
        # Configuration was first parsed before a possible --replace delay.
        # Re-check under the profile lock, before opening the durable inbox.
        if not self._current():
            raise ChannelError("档案已变化，请重新启动网关")
        from .runtime import Runtime

        self.runtime = Runtime(self.settings)
        pending = await asyncio.to_thread(self.runtime.pending)

        def ready():
            if not self._current():
                return
            self._status("running")
            self._running = True
            routes = {(b.principal, b.route): b for b in self.config.bindings}
            for token, principal, route in pending:
                binding = routes.get((principal, route))
                if binding:
                    self._enqueue(binding, token)
            # The SDK retains this callback for the lifetime of the socket.
            pending.clear()
            self._ready.set()
            log.info(
                "Marlow 已连接 %s，已绑定 %d 个私聊身份。请在私聊中发「帮助」试用。",
                self.config.platform,
                len(self.config.bindings),
            )

        async with connect(self.config.platform, self.config.account) as self.channel:
            background = None
            if self.settings.sync_seconds:
                from .feed import refresh

                background = asyncio.create_task(refresh(self.runtime, self._stop))
            try:
                await _listen(self.channel, self._receive, ready, self._stop)
            finally:
                # Do not close a live sender while recording an in-flight receipt.
                # Accepted and unclaimed work resumes on the next startup.
                self._shutdown()
                await asyncio.gather(*self._workers)
                if background is not None:
                    await background

    async def serve(self) -> bool:
        self.failed = False
        reason = None
        self._status("starting")
        try:
            await self._run()
        except ChannelError as exc:
            reason = str(exc)
        except Exception:
            reason = "请检查数字孪生依赖、档案、机器人凭证和网络"
        finally:
            self._running = False
            self._shutdown()
            if self.failed:
                reason = "私聊处理异常，请检查本地收件和投递状态"
            self._status("startup_failed" if reason else "stopped", reason)
        if reason:
            log.error("Twin gateway unavailable. %s", reason)
            return False
        return True
