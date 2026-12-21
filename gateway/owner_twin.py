"""Owner-only /twin on an existing Telegram bot. No second polling client."""

from __future__ import annotations

import asyncio
import json
import logging
import re

from agent.memory_workspace import LOCAL_OWNER
from gateway.personal_followups import _verified
from marlow_constants import get_marlow_home
from marlow_twin.config import load
from marlow_twin.gateway import delivery_text, parse_gateway
from marlow_twin.gateway_channels import Telegram, telegram_message
from marlow_twin.provider import ProviderError
from marlow_twin.runtime import Runtime

log = logging.getLogger(__name__)
_HELP = """{intro}

/twin 教我 门店整批设备离线时，先查网关，因为它们共用一个出口。
核对预览后，点「确认保存」或「取消」。
/twin 记忆
/twin 门店的设备同时离线，先查什么？
/twin 进度

只有确认后才保存教学。发 /twin 帮助 查看更多用法。"""


class _Codex:
    """Use the work profile's tool-free JSON inference, never its agent thread."""

    def __init__(self, profile, current):
        self.profile = profile
        self.current = current

    def complete(self, *, instructions, payload, schema):
        from agent.personal_inference import infer_json

        if not self.current():
            raise PermissionError
        try:
            prompt = (
                instructions
                + "\n\nJSON input:\n"
                + json.dumps(payload, ensure_ascii=False)
            )
            result = infer_json(self.profile, prompt, schema)
        except (ValueError, RuntimeError, TimeoutError, PermissionError):
            raise ProviderError("unavailable") from None
        if not self.current():
            raise PermissionError
        return result


_LABELS = {
    "lesson": "确认保存",
    "lessons": "全部保存",
    "forget": "确认删除",
    "restore": "确认恢复",
    "extract": "确认提炼",
    "publish": "确认发布",
    "erase": "确认清除",
    "refresh": "更新背景",
    "answer": "确认答复",
    "share": "确认转交",
}


def keyboard(action, key):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(_LABELS[action], callback_data=f"tw:y:{key}"),
            InlineKeyboardButton("取消", callback_data=f"tw:n:{key}"),
        ]
    ])


async def dispatch(event, bot, authorized, *, query=None, automatic=False, spoken=False):
    """Caller serializes this one private route, including the delivery receipt."""
    home = get_marlow_home()
    source = event.source
    raw = event.raw_message if query is None else query.message
    if not bot or not raw or raw.get_bot() is not bot or not authorized():
        return
    if query is None:
        msg = telegram_message(raw)
        # A speech transcript is accepted only from the runner's live,
        # original-event binding. It can propose a lesson, never a command.
        spoken = spoken and automatic and bool(getattr(raw, "voice", None))
        original = event.text if spoken else (msg.text if msg else "")
        if not msg or (msg.user, msg.chat, msg.message_id, original) != (
            source.user_id,
            source.chat_id,
            event.message_id,
            event.text,
        ):
            return
        parts = original.split(maxsplit=1)
        if automatic:
            from agent.personal_memory import is_twin_rule

            if not is_twin_rule(original) or not authorized(require_auto=True):
                return
        elif parts[0].lower() not in ("/twin", "/twin@" + bot.username.lower()):
            return
    else:
        decision = re.fullmatch(r"tw:([yn]):([0-9a-f]{32})", query.data)
        if (
            not decision
            or not query.id
            or query.inline_message_id
            or query.get_bot() is not bot
            or not raw.from_user
            or raw.from_user.id != bot.id
            or not raw.from_user.is_bot
            or raw.forward_origin
            or raw.via_bot
            or raw.sender_chat
            or raw.business_connection_id
            or raw.is_topic_message
            or getattr(raw, "direct_messages_topic", None)
        ):
            return
    directory = home / "profiles" / "owner-twin"
    if directory.resolve() != directory or not (directory / "twin.json").is_file():
        return
    cfg = load(directory)
    if cfg.owner != LOCAL_OWNER or cfg.guests or cfg.model != "offline":
        return
    channel = parse_gateway(cfg)
    (binding,) = channel.bindings
    if (channel.platform, channel.account, binding.user, binding.chat) != (
        "telegram",
        str(bot.id),
        source.user_id,
        source.chat_id,
    ):
        return
    info = (directory / "twin.json").stat()
    if int(raw.date.timestamp()) < int(max(info.st_mtime, info.st_ctime)):
        return

    # A callback may be waiting on a Telegram acknowledgement while the
    # owner turns learning off. Recheck that authorization after the await.
    require_auto = automatic or (query is not None and authorized(require_auto=True))

    def current():
        return (
            authorized(require_auto=require_auto)
            and _verified(home, source)
            and cfg.current()
        )

    if not current():
        return
    runtime = await asyncio.to_thread(Runtime, cfg, provider=_Codex(home, current))
    expected = None
    if query is None:
        if automatic:
            # Only a teaching preview, never execute a command inferred from prose.
            text = "教我 " + re.sub(r"^教我[ ：:]+", "", original.strip())
        else:
            text = parts[1] if len(parts) > 1 else "帮助"
        message_id = msg.message_id
    else:
        card = await asyncio.to_thread(
            runtime.preview_for,
            binding.principal,
            binding.route,
            receipt=event.message_id,
            allow_automatic=require_auto,
        )
        if not card or card[2] != decision[2] or not current():
            return
        _, code, expected = card
        text = f"确认 {code}" if decision[1] == "y" else "取消"
        message_id = f"callback:{query.id}"
        await query.answer()
    if not current():
        return True
    token = await asyncio.to_thread(
        runtime.accept,
        binding.principal,
        binding.route,
        message_id,
        text,
        replace_interrupted=True,
    )
    if not token or not current():
        return True
    await asyncio.to_thread(
        runtime.process, token, expected_preview=expected, automatic_lesson=automatic
    )
    if not current():
        return True
    body = await asyncio.to_thread(runtime.claim, token)
    if body is None:
        return True
    receipt = None
    try:
        markup = None
        if body == "没有执行操作。请用最新预览里的确认码，或回复「取消」。":
            body = "请点击最新预览下方的按钮，选择确认或取消。"
        if query is None and not automatic and len(parts) == 1:
            intro = (
                "日常私聊会自动使用分身记忆。直接告诉我长期做法，新的判断会先发卡片请你确认。"
                if authorized(require_auto=True)
                else "每条分身消息都以 /twin 开头。普通聊天继续交给工作助手。"
            )
            body = _HELP.format(intro=intro)
        suffix = re.search(
            r"\n\n10 分钟内回复「确认 ([0-9a-f]{6})」，或发「取消」。\Z", body
        )
        if suffix:
            card = await asyncio.to_thread(
                runtime.preview_for, binding.principal, binding.route, token=token
            )
            if card and card[1] == suffix[1] and card[0] in _LABELS:
                markup = keyboard(card[0], card[2])
                body = body[: suffix.start()] + "\n\n请在 10 分钟内选择。"
            else:
                body = "这张卡片已失效，请重新发起。"
        if current() and delivery_text("telegram", body) == body:
            async with asyncio.timeout(25):
                if query is None:
                    receipt = await Telegram.send_text(
                        bot, binding.chat, body, reply_markup=markup
                    )
                else:
                    # Replace the preview and its buttons in place. A second
                    # confirmation (e.g. an extracted lesson) gets a fresh key.
                    edited = await query.edit_message_text(
                        text=body,
                        parse_mode=None,
                        disable_web_page_preview=True,
                        reply_markup=markup,
                    )
                    if (
                        edited
                        and str(edited.message_id) == event.message_id
                        and edited.chat.type == "private"
                        and str(edited.chat.id) == binding.chat
                    ):
                        receipt = event.message_id
    except Exception:
        # Once claimed, a lost card delivery must not fall through to the
        # ordinary agent, which would execute the same message a second time.
        if not automatic:
            raise
    finally:
        await asyncio.to_thread(runtime.finish, token, receipt)
        if not receipt:
            log.warning("Twin delivery unconfirmed. No automatic retry.")
    return True
