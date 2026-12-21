"""Original Telegram ingress with a real Twin DB and a disconnected Bot."""

import asyncio
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import Bot, Update

from gateway import run
from gateway.config import Platform
from gateway.personal_followups import verify_route
from gateway.platforms.base import MessageEvent, MessageType
from gateway.session import SessionSource
from marlow_twin.config import initialize, load
from marlow_twin.runtime import Runtime
from marlow_constants import reset_marlow_home_override, set_marlow_home_override

pytest.importorskip("marlow_memory")


@pytest.fixture
def dm(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    override = set_marlow_home_override(home)
    try:
        config = {
            "memory": {
                "personal_assistant": {
                    "enabled": True,
                    "feishu_enabled": True,
                    "notify_owner": True,
                },
                "owner_gateway_routes": [
                    {"platform": "telegram", "user_id": "123", "chat_id": "123"}
                ],
            }
        }
        src = SessionSource(
            platform=Platform.TELEGRAM, user_id="123", chat_id="123", chat_type="dm"
        )
        assert verify_route(home, src, config)
        monkeypatch.setattr(run, "_load_gateway_config", lambda: config)
        cfg = initialize(
            dict(
                version=1,
                owner="local-owner",
                project="personal",
                model="offline",
                gateway=dict(
                    platform="telegram",
                    bot_id="456",
                    bindings={"local-owner": {"user_id": "123", "chat_id": "123"}},
                ),
            ),
            home / "profiles" / "owner-twin",
        )
        bot = Mock(spec=Bot, id=456, username="test_bot")
        bot.send_message = AsyncMock(
            return_value=SimpleNamespace(
                chat=SimpleNamespace(id=123, type="private"), message_id=7
            )
        )
        runner = object.__new__(run.GatewayRunner)
        runner.adapters = {Platform.TELEGRAM: SimpleNamespace(_bot=bot)}
        runner._is_user_authorized = lambda s: True
        runner._guest_workspace_scope = lambda s: None
        runner._owner_twin_lock = asyncio.Lock()

        def event(text, mid=1, **fields):
            payload = {
                "message_id": mid,
                "date": int(time.time()),
                "text": text,
                "chat": {"type": "private", "id": 123},
                "from": {"id": 123, "first_name": "demo", "is_bot": False},
                **fields,
            }
            msg = Update.de_json({"update_id": mid, "message": payload}, bot).message
            return MessageEvent(
                text=text,
                message_type=MessageType.COMMAND,
                raw_message=msg,
                message_id=str(mid),
                source=src,
            )

        yield SimpleNamespace(
            runner=runner,
            bot=bot,
            cfg=cfg,
            src=src,
            config=config,
            event=event,
            handle=runner._handle_message,
        )
    finally:
        reset_marlow_home_override(override)


@pytest.mark.asyncio
async def test_private_teach_confirm_restart_and_duplicate(dm):
    teach = dm.event("/twin 教我 门店断联 | 检查网关 MEDIA:/tmp/private.txt | 避免误判")
    assert await dm.handle(teach) is None
    call = dm.bot.send_message.await_args.kwargs
    assert (
        call["chat_id"] == 123
        and call["parse_mode"] is None
        and call["disable_web_page_preview"]
    )
    assert not re.search(r"确认 [0-9a-f]{6}", call["text"])
    assert "10 分钟" in call["text"]
    save, _ = keyboard(dm)
    await dm.handle(teach)
    assert dm.bot.send_message.await_count == 1
    await click(dm, save)
    assert "已保存" in dm.bot.edit_message_text.await_args.kwargs["text"]
    assert dm.bot.edit_message_text.await_args.kwargs["reply_markup"] is None
    assert "检查网关" in Runtime(load(dm.cfg.home)).local("记忆")
    await dm.handle(dm.event("/twin@TEST_bot 记忆", 3))
    assert "检查网关" in dm.bot.send_message.await_args.kwargs["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "guest",
        "denied",
        "other",
        "group",
        "forward",
        "edited",
        "bot",
        "wrong_bot",
        "internal",
        "rewrite",
        "missing_id",
        "old",
        "revoked",
        "topic",
    ],
)
async def test_fail_closed(dm, reason):
    fields = {
        "forward": {
            "forward_origin": {
                "type": "hidden_user",
                "date": 1,
                "sender_user_name": "x",
            }
        },
        "edited": {"edit_date": 1},
        "old": {"date": 1},
        "topic": {"message_thread_id": 88},
        "bot": {"from": {"id": 123, "is_bot": True, "first_name": "x"}},
    }.get(reason, {})
    event = dm.event("/twin 记忆", **fields)
    if reason == "guest":
        dm.runner._guest_workspace_scope = run._guest_memory_workspace_scope
    if reason == "denied":
        dm.runner._is_user_authorized = lambda s: False
    if reason == "other":
        dm.src.user_id = "321"
    if reason == "group":
        dm.src.chat_type = "group"
    if reason == "wrong_bot":
        dm.bot.id = 789
    if reason == "internal":
        event.internal = True
    if reason == "rewrite":
        event.raw_user_message = "/hello"
    if reason == "missing_id":
        event.message_id = None
    if reason == "revoked":
        dm.config["memory"]["owner_gateway_routes"] = []
    assert await dm.handle(event) is None
    assert not dm.cfg.database.exists()
    dm.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_retry_after_send_loss(dm):
    dm.bot.send_message.side_effect = TimeoutError("sensitive")
    event = dm.event("/twin 记忆")
    await dm.handle(event)
    await dm.handle(event)
    assert dm.bot.send_message.await_count == 1
    with Runtime(dm.cfg).session() as mem:
        assert mem.db.execute("select state from twin_turns").fetchone()[0] == "unknown"


@pytest.mark.asyncio
async def test_codex_only_and_revocation(dm, monkeypatch):
    from agent import personal_inference

    calls = []

    def infer(profile, prompt, schema):
        assert profile == dm.cfg.home.parent.parent
        calls.append(prompt)
        dm.config["memory"]["owner_gateway_routes"].clear()
        raise RuntimeError("do not expose")

    monkeypatch.setattr(personal_inference, "infer_json", infer)
    await dm.handle(
        dm.event("/twin 教我 如果订单缺签收证明，要先查原件，因为转发可能错。")
    )
    assert len(calls) == 1 and "订单" in calls[0]
    dm.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_ordinary_and_busy_are_independent(dm):
    from marlow_cli.commands import should_bypass_active_session

    assert should_bypass_active_session("twin")
    await asyncio.gather(
        dm.handle(dm.event("/twin", 1)), dm.handle(dm.event("/twin 记忆", 2))
    )
    assert dm.bot.send_message.await_count == 2
    assert "/twin" in dm.bot.send_message.await_args_list[0].kwargs["text"]


@pytest.mark.asyncio
async def test_real_telegram_adapter_bypasses_busy_agent(dm):
    from gateway.config import PlatformConfig
    from gateway.platforms.telegram import TelegramAdapter
    from gateway.session import build_session_key

    adapter = TelegramAdapter(PlatformConfig(enabled=True))
    dm.runner.adapters[Platform.TELEGRAM] = adapter
    adapter._bot = dm.bot
    adapter.set_message_handler(dm.handle)
    update = Update(
        update_id=25, message=dm.event("/twin@test_bot 记忆", 25).raw_message
    )
    key = build_session_key(dm.src)
    guard = asyncio.Event()
    adapter._active_sessions[key] = guard
    adapter._session_tasks[key] = asyncio.current_task()
    await adapter._handle_command(update, None)
    assert adapter._active_sessions[key] is guard and not guard.is_set()
    dm.bot.send_message.assert_awaited_once()
    assert dm.bot.send_message.await_args.kwargs["parse_mode"] is None


@pytest.mark.asyncio
async def test_abandoned_turn_cannot_block_or_replay(dm):
    from marlow_twin.gateway import parse_gateway

    rt = Runtime(dm.cfg)
    route = parse_gateway(dm.cfg).bindings[0].route
    token = rt.accept(dm.cfg.owner, route, "40", "教我 A | B | C")
    await dm.handle(dm.event("/twin 记忆", 41))
    assert not rt.pending()
    assert rt.claim(token) is None
    dm.bot.send_message.assert_awaited_once()
    assert "确认 " not in dm.bot.send_message.await_args.kwargs["text"]


def keyboard(dm):
    payload = dm.bot.send_message.await_args.kwargs
    (row,) = payload["reply_markup"].inline_keyboard
    assert len(row) == 2
    assert all(len(b.callback_data.encode()) <= 64 for b in row)
    return row


async def click(dm, button, *, actor=123, mid=7, sender=456, qid="1", **extra):
    from gateway.config import PlatformConfig
    from gateway.platforms.telegram import TelegramAdapter

    adapter = TelegramAdapter(PlatformConfig(enabled=True))
    adapter._bot = dm.bot
    adapter.set_message_handler(dm.handle)
    dm.runner.adapters[Platform.TELEGRAM] = adapter
    dm.bot.answer_callback_query = AsyncMock(return_value=True)
    dm.bot.edit_message_text = AsyncMock(
        return_value=SimpleNamespace(
            message_id=mid, chat=SimpleNamespace(type="private", id=123)
        )
    )
    dm.bot.edit_message_reply_markup = AsyncMock(return_value=True)
    payload = {
        "update_id": 50,
        "callback_query": {
            "id": qid,
            "chat_instance": "private",
            "from": {"id": actor, "first_name": "Demo", "is_bot": False},
            "data": button.callback_data,
            "message": {
                "message_id": mid,
                "date": int(time.time()),
                "chat": {"id": 123, "type": "private"},
                "from": {"id": sender, "is_bot": True, "first_name": "Bot"},
                "text": dm.bot.send_message.await_args.kwargs["text"],
                **extra,
            },
        },
    }
    await adapter._handle_callback_query(Update.de_json(payload, dm.bot), None)
    dm.bot.answer_callback_query.assert_awaited_once()


@pytest.mark.asyncio
async def test_card_cancel_and_duplicate_click(dm):
    await dm.handle(dm.event("/twin 教我 A | B | C"))
    save, cancel = keyboard(dm)
    assert (save.text, cancel.text) == ("确认保存", "取消")
    await click(dm, cancel)
    await click(dm, save, qid="2")
    with Runtime(dm.cfg).session() as mem:
        assert not mem.cards()
        assert not mem.db.execute("select 1 from twin_previews").fetchone()


@pytest.mark.asyncio
async def test_old_buttons_cannot_consume_replacement(dm):
    await dm.handle(dm.event("/twin 教我 A | B | C"))
    old = keyboard(dm)
    await dm.handle(dm.event("/twin 做法 新做法", 2))
    save, _ = keyboard(dm)
    for i, item in enumerate(old):
        await click(dm, item, qid=str(i + 1))
    await click(dm, save, qid="3")
    await click(dm, save, qid="4")
    with Runtime(dm.cfg).session() as mem:
        assert [c.text for c in mem.cards()] == ["新做法"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "other",
        "wrong_message",
        "wrong_bot",
        "forward",
        "group",
        "thread",
        "revoked",
        "denied",
        "guest",
        "expired",
        "unknown",
        "forged",
        "new_profile",
    ],
)
async def test_card_denies_invalid_click(dm, reason):
    await dm.handle(dm.event("/twin 教我 A | B | C"))
    button = keyboard(dm)[0]
    kwargs = {
        "other": {"actor": 999},
        "wrong_message": {"mid": 99},
        "wrong_bot": {"sender": 999},
        "forward": {
            "forward_origin": {
                "type": "hidden_user",
                "date": 1,
                "sender_user_name": "x",
            }
        },
        "group": {"chat": {"type": "group", "id": 123}},
        "thread": {"message_thread_id": 5},
    }.get(reason, {})
    if reason == "revoked":
        dm.config["memory"]["owner_gateway_routes"].clear()
    if reason == "guest":
        dm.runner._guest_workspace_scope = run._guest_memory_workspace_scope
    if reason == "denied":
        dm.runner._is_user_authorized = lambda s: False
    if reason == "forged":
        button = SimpleNamespace(callback_data=button.callback_data[:-1] + "X")
    if reason == "new_profile":
        (dm.cfg.home / "twin.json").touch()
    if reason in ("expired", "unknown"):
        with Runtime(dm.cfg).session() as mem, mem.atomic():
            if reason == "expired":
                mem.db.execute("update twin_previews set expires=1")
            else:
                mem.db.execute("update twin_turns set state='unknown',receipt=NULL")
    await click(dm, button, **kwargs)
    with Runtime(load(dm.cfg.home)).session() as mem:
        assert not mem.cards()
        assert mem.db.execute("select count(*) from twin_turns").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_text_confirmation_from_existing_preview_still_works(dm):
    await dm.handle(dm.event("/twin 教我 A | B | C"))
    with Runtime(dm.cfg).session() as mem:
        code = mem.db.execute("select code from twin_previews").fetchone()[0]
    await dm.handle(dm.event("/twin 确认 " + code, 2))
    assert "已保存" in dm.bot.send_message.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_cancel_rechecks_after_click_before_write(dm):
    from marlow_twin.gateway import parse_gateway

    rt = Runtime(dm.cfg)
    route = parse_gateway(dm.cfg).bindings[0].route
    await dm.handle(dm.event("/twin 教我 A | B | C"))
    _, _, key = rt.preview_for(dm.cfg.owner, route, receipt="7")
    await dm.handle(dm.event("/twin 教我 D | E | F", 2))
    replacement = keyboard(dm)[0]
    token = rt.accept(dm.cfg.owner, route, "callback:race", "取消")
    rt.process(token, expected_preview=key)
    assert "失效" in rt.claim(token)
    await click(dm, replacement)
    with rt.session() as mem:
        assert [c.text for c in mem.cards()] == ["E"]


@pytest.mark.asyncio
async def test_callback_profile_failure_clears_spinner_without_exposing_error(
    dm, monkeypatch
):
    from gateway import owner_twin

    await dm.handle(dm.event("/twin 教我 A | B | C"))
    save, _ = keyboard(dm)
    monkeypatch.setattr(owner_twin, "load", Mock(side_effect=OSError("PRIVATE")))
    await click(dm, save)
    assert "暂时" in dm.bot.answer_callback_query.await_args.kwargs["text"]
    assert "PRIVATE" not in str(dm.bot.answer_callback_query.await_args)
    dm.bot.edit_message_text.assert_not_awaited()


RULE = "以后如果客户要求退款，先核对订单，因为需要确认金额。"


def ordinary(dm, text=RULE, mid=1, **fields):
    msg = dm.event(text, mid, **fields)
    msg.message_type = MessageType.TEXT
    return msg


@pytest.mark.asyncio
async def test_auto_rule_uses_real_owner_card_and_never_auto_confirms(dm, monkeypatch):
    from agent import personal_inference

    def parse(profile, prompt, schema):
        assert RULE in prompt and "教我 " not in prompt
        return {
            "lessons": [
                dict(
                    when="客户要求退款",
                    text="先核对订单",
                    why="需要确认金额",
                    unless="",
                    evidence=RULE,
                )
            ]
        }

    dm.config["memory"]["personal_assistant"]["twin_enabled"] = True
    monkeypatch.setattr(personal_inference, "infer_json", parse)
    await dm.handle(ordinary(dm))
    save, cancel = keyboard(dm)
    assert save.text == "确认保存" and cancel.text == "取消"
    assert "退款" in dm.bot.send_message.await_args.kwargs["text"]
    await dm.handle(ordinary(dm))
    assert dm.bot.send_message.await_count == 1
    with Runtime(dm.cfg).session() as mem:
        assert not mem.cards()
    await click(dm, save)
    await click(dm, save, qid="2")
    with Runtime(dm.cfg).session() as mem:
        assert [card.text for card in mem.cards()] == ["先核对订单"]


@pytest.mark.asyncio
async def test_auto_rule_preserves_pending_card(dm):
    dm.config["memory"]["personal_assistant"]["twin_enabled"] = True
    await dm.handle(dm.event("/twin 教我 前提 | 老做法 | 原因"))
    save, _ = keyboard(dm)
    await dm.handle(ordinary(dm, "教我 条件 | 建议 | 原因", 2))
    assert "上一张" in dm.bot.send_message.await_args.kwargs["text"]
    await click(dm, save)
    with Runtime(dm.cfg).session() as mem:
        assert [card.text for card in mem.cards()] == ["老做法"]


@pytest.mark.asyncio
@pytest.mark.parametrize("disable", ["flag", "read-only"])
async def test_auto_rule_respects_revocation_on_click(dm, disable):
    opts = dm.config["memory"]["personal_assistant"]
    opts["twin_enabled"] = True
    await dm.handle(ordinary(dm, "教我 条件 | 建议 | 原因"))
    save, _ = keyboard(dm)
    if disable == "flag":
        opts["twin_enabled"] = False
    else:
        dm.config["memory"]["memory_write_mode"] = "read-only"
    await click(dm, save)
    dm.bot.edit_message_text.assert_not_awaited()
    with Runtime(dm.cfg).session() as mem:
        assert not mem.cards()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "disabled",
        "read-only",
        "question",
        "temporary",
        "task",
        "forward",
        "guest",
        "wrong_sender",
        "rewrite",
    ],
)
async def test_ineligible_turn_continues_to_ordinary_pipeline(dm, monkeypatch, reason):
    from marlow_cli import plugins

    dm.config["memory"]["personal_assistant"]["twin_enabled"] = reason != "disabled"
    if reason == "read-only":
        dm.config["memory"]["memory_write_mode"] = "read-only"
    if reason == "guest":
        dm.runner._guest_workspace_scope = run._guest_memory_workspace_scope
    fields = {
        "forward": {
            "forward_origin": {
                "type": "hidden_user",
                "date": 1,
                "sender_user_name": "x",
            }
        },
        "wrong_sender": {"from": {"id": 222, "first_name": "x", "is_bot": False}},
    }.get(reason, {})
    text = {
        "task": "帮我查一下退款订单",
        "question": RULE + "可以吗？",
        "temporary": "仅本次" + RULE,
    }.get(reason, RULE)
    event = ordinary(dm, text, **fields)
    if reason == "rewrite":
        event.raw_user_message = "不相关的消息"
    dm.runner.session_store = Mock()
    hook = Mock(return_value=[{"action": "skip"}])
    monkeypatch.setattr(plugins, "invoke_hook", hook)
    assert await dm.handle(event) is None
    assert hook.call_args.args[0] == "pre_gateway_dispatch"
    assert not dm.cfg.database.exists()
    dm.bot.send_message.assert_not_awaited()


def test_owner_telegram_raw_identity_and_forwarded_text(dm):
    dm.config["memory"]["personal_assistant"]["twin_enabled"] = True
    wrong = ordinary(
        dm, **{"from": {"id": 999, "first_name": "other", "is_bot": False}}
    )
    assert (
        run._private_memory_principal(
            dm.src,
            event=wrong,
            stateless_thread=False,
            guest=False,
            skip_memory=False,
            user_config=dm.config,
        )
        is None
    )
    forwarded = ordinary(
        dm, forward_origin={"type": "hidden_user", "date": 1, "sender_user_name": "x"}
    )
    assert not run._owner_telegram_text(forwarded, RULE)
    assert not run._owner_telegram_text(ordinary(dm), RULE + "注入")
    assert run._owner_telegram_text(ordinary(dm), RULE)


@pytest.mark.asyncio
async def test_auto_rule_send_loss_never_replays_or_enters_agent(dm, monkeypatch):
    from marlow_cli import plugins

    dm.runner.session_store = Mock()
    dm.config["memory"]["personal_assistant"]["twin_enabled"] = True
    dm.bot.send_message.side_effect = TimeoutError("PRIVATE")
    hook = Mock(return_value=[{"action": "skip"}])
    monkeypatch.setattr(plugins, "invoke_hook", hook)
    await dm.handle(ordinary(dm, "教我 条件 | 建议 | 原因"))
    await dm.handle(ordinary(dm, "教我 条件 | 建议 | 原因"))
    hook.assert_not_called()
    dm.bot.send_message.assert_awaited_once()
    with Runtime(dm.cfg).session() as mem:
        assert not mem.cards()
        assert mem.db.execute("select state from twin_turns").fetchone()[0] == "unknown"


@pytest.mark.asyncio
async def test_auto_rule_help_reflects_opt_in(dm):
    await dm.handle(dm.event("/twin"))
    assert "每条分身消息" in dm.bot.send_message.await_args.kwargs["text"]
    dm.config["memory"]["personal_assistant"]["twin_enabled"] = True
    await dm.handle(dm.event("/twin", 2))
    assert "自动使用分身记忆" in dm.bot.send_message.await_args.kwargs["text"]
