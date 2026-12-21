"""Receipt-bound Telegram acknowledgement of a single uncertain operation."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from pathlib import Path
import re
import secrets
from time import monotonic

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message

from gateway.config import Platform
from gateway.session import SessionSource
from marlow_constants import get_marlow_home
from marlow_twin.gateway_channels import telegram_message

_LOG = logging.getLogger(__name__)
_TTL = 600
_LABELS = {
    "send_message": "发送消息",
    "terminal": "执行命令",
    "write_file": "写入文件",
    "patch": "修改文件",
    "cronjob": "调整定时任务",
    "skill_manage": "管理技能",
    "delegate_task": "委派任务",
    "browser_navigate": "访问网页",
    "browser_click": "点击网页按钮",
    "browser_type": "填写网页内容",
    "browser_press": "在网页中按键",
}


@dataclass
class _Card:
    runner: object
    bot: object
    source: SessionSource
    profile: Path
    conversation: str
    session: str
    run_id: int
    kind: str
    receipt: int = 0
    expires: float = 0.0

    def arguments(self):
        return (
            self.profile,
            self.session,
            self.conversation,
            self.source.user_id,
            self.source.chat_id,
            self.run_id,
        )

    def current(self, adapter):
        entry = self.runner.session_store._entries.get(self.conversation)
        return (
            entry is not None
            and entry.session_id == self.session
            and get_marlow_home() == self.profile
            and self.runner.adapters.get(Platform.TELEGRAM) is adapter
            and adapter._bot is self.bot
            and self.runner._session_key_for_source(self.source) == self.conversation
            and self.runner._is_user_authorized(self.source)
        )

    async def valid(self, adapter):
        from agent.codex_recovery import pending_for
        from gateway.voice_addons import _owner

        return (
            self.current(adapter)
            and await asyncio.to_thread(pending_for, *self.arguments()) == self.kind
            and await asyncio.to_thread(
                _owner, self.profile, self.source, str(self.bot.id), self.source.user_id
            )
            and self.current(adapter)
        )


async def offer(runner, event, session_id, notice):
    """Notify only the owner. Never send raw arguments or tool error text."""
    source, raw = event.source, event.raw_message
    if (
        not source
        or source.platform != Platform.TELEGRAM
        or source.chat_type != "dm"
        or source.is_bot
        or source.thread_id
        or event.internal
        or event.external_conversation_snapshot is not None
        or not isinstance(raw, Message)
        or not (raw.text or raw.voice)
        or not session_id
        or not isinstance(notice, dict)
        or type(notice.get("id")) is not int
        or notice["id"] <= 0
        or not isinstance(notice.get("kind"), str)
    ):
        return False
    try:
        adapter = runner.adapters.get(Platform.TELEGRAM)
        msg = telegram_message(raw)
        if (
            not adapter
            or not adapter._bot
            or raw.get_bot() is not adapter._bot
            or not msg
            or (msg.user, msg.chat, msg.message_id)
            != (source.user_id, source.chat_id, event.message_id)
        ):
            return False
        # Keep only the immutable route values, not the message or transcript.
        route = SessionSource(
            platform=Platform.TELEGRAM, chat_id=msg.chat, user_id=msg.user
        )
        card = _Card(
            runner,
            adapter._bot,
            route,
            get_marlow_home(),
            runner._session_key_for_source(source),
            session_id,
            notice["id"],
            notice["kind"],
        )
        if not hasattr(adapter, "_recovery_cards"):
            adapter._recovery_cards = {}
            adapter._recovery_lock = asyncio.Lock()
        async with adapter._recovery_lock:
            if not await card.valid(adapter):
                return False
            cards = adapter._recovery_cards
            previous = [
                k for k, other in cards.items() if other.arguments() == card.arguments()
            ]
            blocked = notice.get("blocked") is True
            if not blocked and any(cards[k].expires > monotonic() for k in previous):
                return True
            nonce = secrets.token_hex(16)
            label = _LABELS.get(card.kind, "上次操作")
            reason = "为避免重复，这次没有重试。" if blocked else "这件事已暂时搁置。"
            receipt = await card.bot.send_message(
                chat_id=int(msg.chat),
                reply_to_message_id=int(msg.message_id),
                parse_mode=None,
                text=(
                    f"我无法确认「{label}」是否完成。{reason}其他对话可以继续。\n\n"
                    "请先核实结果，再解除这项限制。点击不会重跑任务。卡片 10 分钟内有效。"
                ),
                reply_markup=InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton(
                            "已核实，解除限制", callback_data=f"rv:y:{nonce}"
                        ),
                        InlineKeyboardButton("暂不处理", callback_data=f"rv:n:{nonce}"),
                    ]
                ]),
            )
            if (
                not receipt
                or not receipt.message_id
                or receipt.chat.type != "private"
                or str(receipt.chat.id) != msg.chat
                or not card.current(adapter)
            ):
                return False
            for old in previous:
                cards.pop(old, None)
            card.receipt = receipt.message_id
            card.expires = monotonic() + _TTL
            cards[nonce] = card
            asyncio.get_running_loop().call_later(_TTL, cards.pop, nonce, None)
            return True
    except Exception:
        _LOG.warning("Could not deliver private verification card")
        return False


def _matches(adapter, query, card):
    msg, actor = query.message, query.from_user
    return (
        card
        and card.expires > monotonic()
        and not query.inline_message_id
        and query.id
        and isinstance(msg, Message)
        and query.get_bot() is card.bot
        and msg.get_bot() is card.bot
        and adapter._bot is card.bot
        and msg.from_user
        and msg.from_user.is_bot
        and msg.from_user.id == card.bot.id
        and actor
        and actor.is_bot is False
        and str(actor.id) == card.source.user_id
        and msg.chat.type == "private"
        and str(msg.chat.id) == card.source.chat_id
        and msg.message_id == card.receipt
        and not any(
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
        )
    )


async def callback(adapter, query):
    """Acknowledge immediately and resolve off the Telegram update loop."""
    match = re.fullmatch(r"rv:([yn]):([0-9a-f]{32})", query.data)
    cards = getattr(adapter, "_recovery_cards", {})
    card = cards.get(match[2]) if match else None
    try:
        if not _matches(adapter, query, card) or not card.current(adapter):
            await query.answer("卡片已失效。")
            return
        await query.answer()
    except Exception:
        # Never include the private card nonce or the SDK exception in logs.
        _LOG.warning("Could not acknowledge Telegram verification")
        return
    task = asyncio.create_task(_act(adapter, card, match[2], match[1] == "y"))
    adapter._background_tasks.add(task)
    task.add_done_callback(adapter._background_tasks.discard)


async def _act(adapter, card, nonce, confirm):
    from agent.codex_recovery import resolve_for

    try:
        async with adapter._recovery_lock:
            cards = adapter._recovery_cards
            if cards.get(nonce) is not card or not await card.valid(adapter):
                return
            if cards.get(nonce) is not card or card.expires <= monotonic():
                return
            if not confirm:
                text = "已暂缓。其他对话可以继续。"
            else:
                try:
                    resolved = await asyncio.to_thread(resolve_for, *card.arguments())
                except TimeoutError:
                    # A busy conversation lease leaves the original card usable.
                    if card.current(adapter):
                        await card.bot.send_message(
                            chat_id=int(card.source.chat_id),
                            reply_to_message_id=card.receipt,
                            text="对话正忙，稍后可以再点一次原卡片。",
                            parse_mode=None,
                        )
                    return
                text = (
                    "已解除这项限制。没有重跑旧任务。"
                    if resolved
                    else "未解除限制，操作状态已变化。"
                )
            cards.pop(nonce, None)
        if card.current(adapter):
            await card.bot.edit_message_text(
                chat_id=int(card.source.chat_id),
                message_id=card.receipt,
                text=text,
                reply_markup=None,
                parse_mode=None,
            )
    except Exception:
        _LOG.warning("Private verification action unavailable")
