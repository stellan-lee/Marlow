"""Owner-only speech add-ons. Pending cards keep the original SDK event, never audio."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import json
import logging
import re
import secrets
import time

from agent.memory_workspace import LOCAL_OWNER, gateway_memory_principal
from gateway.config import Platform
from gateway.platforms.base import MessageType, coerce_plaintext_gateway_command
from gateway.session import build_session_key
from marlow_cli import voice
from marlow_constants import get_marlow_home

_LOG = logging.getLogger(__name__)
_TTL = 600
_PROMPTS = {
    "stt": (
        "还没安装语音转文字。安装后，我会在这台 Mac 上用 Whisper 转写并处理刚才的语音，无需重发。",
        "安装并处理语音",
    ),
    "tts": (
        "文字回复已发出。安装本机语音合成插件后，我会补发这条回复的语音，以后语音提问也会收到语音回复。",
        "安装并朗读",
    ),
}


@dataclass
class _Pending:
    event: object
    binding: tuple
    kind: str
    receipt: str
    expires: float
    reply: str


def _owner(profile, source, account, actor):
    """Validate app-scoped identity separately from normal channel access."""
    from agent import personal_docs, personal_memory
    from gateway.personal_followups import _verified
    from marlow_cli.config import read_raw_config

    config = read_raw_config()
    prefs = personal_memory.settings(config)
    if not prefs or profile != get_marlow_home():
        return False
    if source.platform == Platform.TELEGRAM:
        routes = config["memory"].get("owner_gateway_routes")
        if gateway_memory_principal(
            "telegram", actor, chat_id=source.chat_id, owner_routes=routes
        ) != LOCAL_OWNER or not _verified(profile, source):
            return False
        from marlow_twin.config import load
        from marlow_twin.gateway import parse_gateway

        cfg = load(profile / "profiles" / "owner-twin")
        channel = parse_gateway(cfg)
        return (
            cfg.owner == LOCAL_OWNER
            and not cfg.guests
            and channel.platform == "telegram"
            and channel.account == account
            and any(
                b.user == actor and b.chat == source.chat_id for b in channel.bindings
            )
        )
    if source.platform == Platform.FEISHU and prefs.get("feishu_enabled") is True:
        lark = prefs.get("lark_profile", "")
        current, uid = personal_docs._account(lark)
        # Feishu open IDs are specific to the app. Match the same account
        # fingerprint used by the authorized document sync, never a display name.
        return (
            uid == actor
            and current == personal_docs._digest(json.dumps([account, actor, lark]))
            and current == personal_docs._load(profile).get("account")
        )
    return False


def attach(runner, platform, adapter):
    if platform in (Platform.TELEGRAM, Platform.FEISHU):
        adapter.voice_service = VoiceService(runner)


class VoiceService:
    def __init__(self, runner):
        self.runner = runner
        self.profile = get_marlow_home()
        self.pending = {}
        self.seen = {}
        self.active = {}
        self.replies = {}
        self.processing = asyncio.Lock()
        self.epochs = {}

    def invalidate(self, session_key):
        """Discard pre-stop speech, including work still in native threads."""
        if session_key not in self.epochs:
            return
        self.epochs[session_key] += 1
        for nonce, card in list(self.pending.items()):
            if card.binding[4] == session_key:
                self.pending.pop(nonce, None)

    def _current(self, binding):
        return self.epochs.get(binding[4]) == binding[5]

    async def _binding(self, adapter, event):
        try:
            source = event.source
            if (
                event.internal
                or event.external_conversation_snapshot is not None
                or source.chat_type != "dm"
                or source.thread_id
                or source.is_bot
                or self.runner.adapters.get(source.platform) is not adapter
                or not self.runner._is_user_authorized(source)
            ):
                return None
            bound = adapter.voice_binding(event)
            if not bound or not all(bound) or not event.message_id:
                return None
            key = build_session_key(source)
            epoch = self.epochs.setdefault(key, 0)
            if not await asyncio.to_thread(_owner, self.profile, source, *bound):
                return None
            if (
                self.runner.adapters.get(source.platform) is not adapter
                or self.epochs[key] != epoch
                or adapter.voice_binding(event) != bound
                or not self.runner._is_user_authorized(source)
            ):
                return None
            return (*bound, source.chat_id, event.message_id, key, epoch)
        except Exception:
            return None

    async def _note(self, adapter, event, text):
        try:
            await adapter.send(event.source.chat_id, text, reply_to=event.message_id)
        except Exception:
            _LOG.warning("Could not deliver private voice status")

    async def _offer(self, adapter, event, binding, kind, reply=""):
        if len(self.pending) >= 16:
            await self._note(
                adapter, event, "待确认的语音较多，请先处理前面的安装卡片。"
            )
            return
        body, label = _PROMPTS[kind]
        nonce = secrets.token_hex(16)
        receipt = await adapter.voice_card(
            event, body + "\n\n仅本人可操作，10 分钟内有效。", label, nonce
        )
        if not self._current(binding):
            return
        if not receipt:
            raise RuntimeError("Missing card receipt")
        self.pending[nonce] = _Pending(
            event, binding, kind, str(receipt), time.monotonic() + _TTL, reply
        )
        asyncio.get_running_loop().call_later(_TTL, self._expire, adapter, nonce)

    def _expire(self, adapter, nonce):
        card = self.pending.pop(nonce, None)
        if (
            not card
            or self.runner.adapters.get(card.event.source.platform) is not adapter
        ):
            return
        task = asyncio.create_task(
            self._status(adapter, card, "安装卡片已过期。需要时请重新发送语音。")
        )
        adapter._background_tasks.add(task)
        task.add_done_callback(adapter._background_tasks.discard)

    async def _status(self, adapter, card, text):
        try:
            await adapter.voice_card_status(card.binding[2], card.receipt, text)
        except Exception:
            _LOG.warning("Voice card status unavailable")

    async def action(self, adapter, account, actor, chat, receipt, data):
        match = re.fullmatch(r"vo:([in]):([0-9a-f]{32})", data)
        if not match:
            return
        choice, key = match.groups()
        card = self.pending.get(key)
        if (
            not card
            or card.receipt != receipt
            or card.binding[:3] != (account, actor, chat)
            or await self._binding(adapter, card.event) != card.binding
        ):
            return
        # Reserve after the asynchronous authorization check, before any work.
        if self.pending.pop(key, None) is not card:
            return
        if time.monotonic() >= card.expires or choice == "n":
            await self._status(adapter, card, "已取消，本次不处理。")
            return
        await self._status(adapter, card, "正在检查并安装本地语音插件…")
        try:
            if await self._binding(adapter, card.event) != card.binding:
                return
            await asyncio.to_thread(voice.install, self.profile, card.kind)
        except Exception:
            await self._status(
                adapter, card, "安装未完成。请检查本机语音依赖，再发一条语音重试。"
            )
            return
        if await self._binding(adapter, card.event) != card.binding:
            return
        await self._status(
            adapter,
            card,
            "已安装，正在处理原语音。"
            if card.kind == "stt"
            else "已安装，正在朗读原回复。",
        )
        if card.kind == "stt":
            await self._transcribe(adapter, card.event, card.binding)
        else:
            await self._speak(adapter, card.event, card.binding, card.reply)

    async def receive(self, adapter, event):
        binding = await self._binding(adapter, event)
        if not binding:
            # The ordinary gateway still enforces its normal access checks.
            return False
        now = time.monotonic()
        self.seen = {
            key: stamp for key, stamp in self.seen.items() if now - stamp < 3600
        }
        if binding[:4] in self.seen:
            return True
        self.seen[binding[:4]] = now
        try:
            if not voice.installed(self.profile, "stt"):
                await self._offer(adapter, event, binding, "stt")
            else:
                await self._transcribe(adapter, event, binding)
        except Exception:
            await self._note(adapter, event, "语音服务暂时不可用，请先发文字。")
        return True

    async def _transcribe(self, adapter, event, binding):
        try:
            async with self.processing:
                if await self._binding(adapter, event) != binding:
                    return
                audio = await asyncio.wait_for(adapter.voice_bytes(event), 55)
                if not audio or len(audio) > 12 * 1024 * 1024:
                    raise ValueError("Invalid recording")
                stt = voice.provider(self.profile, "stt")
                text = (
                    await asyncio.wait_for(
                        asyncio.to_thread(stt.transcribe, audio), 180
                    )
                ).strip()
                del audio
            if not self._current(binding):
                return
            if not text:
                await self._note(adapter, event, "没有听清这段语音，请再说一次。")
                return
            turn = replace(
                event, text=text, raw_user_message=text, message_type=MessageType.TEXT
            )
            coerce_plaintext_gateway_command(turn)
            if turn.text != text or text.startswith("/") or len(text) > 8000:
                await self._note(adapter, event, "这条语音无法直接执行，请改发文字。")
                return
            # Keep a voice turn distinct from queued text, including while
            # another reply is streaming. The adapter owns the actual session.
            key = build_session_key(turn.source)
            async with asyncio.timeout(600):
                while key in adapter._active_sessions:
                    if not self._current(binding):
                        return
                    await asyncio.sleep(0.25)
                    adapter._heal_stale_session_lock(key)
            if await self._binding(adapter, turn) != binding:
                return
            if key in adapter._active_sessions:
                await self._note(adapter, event, "对话正忙，语音未执行，请稍后再试。")
                return
            self.active[id(turn)] = (turn, binding, text)
            try:
                task = await adapter.handle_message(turn)
                if task:
                    await task
            finally:
                self.active.pop(id(turn), None)
                self.replies.pop(id(turn), None)
        except Exception:
            await self._note(
                adapter,
                event,
                "语音处理未完成。请确认录音不超过 5 分钟、12 MB，或改发文字。",
            )

    def matches(self, event, text):
        turn = self.active.get(id(event))
        return bool(
            turn
            and turn[0] is event
            and self._current(turn[1])
            and turn[2] == text == event.text
        )

    def record_reply(self, event, text, streamed):
        active = self.active.get(id(event))
        if active and active[0] is event:
            self.replies[id(event)] = (text, streamed)

    def after_delivery(self, adapter, event, delivered):
        reply = self.replies.pop(id(event), None)
        active = self.active.pop(id(event), None)
        if (
            not reply
            or not (delivered or reply[1])
            or not active
            or active[0] is not event
            or not self._current(active[1])
        ):
            return
        task = asyncio.create_task(self._delivered(adapter, event, active[1], reply[0]))
        adapter._background_tasks.add(task)
        task.add_done_callback(adapter._background_tasks.discard)

    async def _delivered(self, adapter, event, binding, text):
        if await self._binding(adapter, event) != binding:
            return
        from agent.redact import redact_sensitive_text

        text = redact_sensitive_text(text, force=True)
        text = re.sub(r"(?s)```.*?```|https?://\S+|MEDIA:\S+", "", text).strip()
        if not text:
            return
        try:
            if voice.installed(self.profile, "tts"):
                await self._speak(adapter, event, binding, text)
            else:
                await self._offer(adapter, event, binding, "tts", text[:1000])
        except Exception:
            await self._note(adapter, event, "文字已送达，语音回复暂不可用。")

    async def _speak(self, adapter, event, binding, text):
        try:
            provider = voice.provider(self.profile, "tts")
            audio = await asyncio.wait_for(
                asyncio.to_thread(provider.synthesize, text), 55
            )
            if await self._binding(adapter, event) == binding:
                await adapter.voice_reply(event, audio)
        except Exception:
            await self._note(adapter, event, "语音生成或发送失败，请查看文字回复。")
