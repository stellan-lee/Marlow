"""Bind a group worker to one administrator approval route for this turn."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import uuid

from gateway.config import Platform
from gateway.session import SessionSource
from gateway.turn_context import TurnContext, reset_current_turn, set_current_turn
from tools import approval


def send_task_failure(runner, adapter, source, loop, text):
    """Use the configured administrator's private Telegram, without buttons."""
    route = runner._resolve_approval_delivery_route(
        origin_adapter=adapter, origin_chat_id=source.chat_id, origin_metadata=None,
        kind="action_intent", source=source,
    )
    if (not route.get("admin_routed") or route.get("admin_platform") != Platform.TELEGRAM
            or not route.get("authorized_user_id") or not route.get("binary")
            or str(route.get("chat_id")) != str(route["authorized_user_id"])
            or (route.get("metadata") or {}).get("thread_id")
            or not loop or not loop.is_running()):
        raise PermissionError("Private administrator notification unavailable")
    message = (f"任务未完成 · {source.platform.value} / {source.user_id}\n"
               f"{text}\n仅通知，无需审批。")
    send = route["adapter"].send(chat_id=route["chat_id"], content=message,
                                 metadata=route.get("metadata"))
    future = asyncio.run_coroutine_threadsafe(send, loop)
    try:
        if future.result(timeout=15).success is not True:
            raise RuntimeError("Task notification failed")
    except Exception:
        future.cancel()
        raise


@contextmanager
def group_turn(adapter, uid, chat_id, loop):
    """Run in the worker thread, with the gateway's live asyncio loop supplied."""
    if not uid or not chat_id:
        raise ValueError("A group requester and chat are required")
    source = SessionSource(platform=Platform.FEISHU, user_id=str(uid),
                           chat_id=str(chat_id), chat_type="group")
    key = "feishu-action-" + uuid.uuid4().hex
    runner = getattr(getattr(adapter, "_message_handler", None), "__self__", None)

    def notify(data):
        if data.get("kind") == "task_failure":
            return send_task_failure(runner, adapter, source, loop, data["text"])
        if data.get("kind") != "action_intent" or not data.get("request_id"):
            raise PermissionError("A request-scoped action intent is required")
        intent = data.get("action_intent")
        if not isinstance(intent, dict) or not intent.get("argument_digest"):
            raise PermissionError("An exact action intent is required")
        # The Telegram renderer has bounded previews. Reject oversized review
        # material so approval can never authorize an unseen command suffix.
        review = json.dumps(intent, ensure_ascii=False)
        if len(review) > 2400:
            raise PermissionError("Split this action into smaller approval requests")
        if runner is None or loop is None or loop.is_closed() or not loop.is_running():
            raise PermissionError("Administrator approval route unavailable")
        route = runner._resolve_approval_delivery_route(
            origin_adapter=adapter, origin_chat_id=str(chat_id), origin_metadata=None,
            kind="action_intent", source=source,
        )
        if (not route.get("admin_routed") or route.get("admin_platform") != Platform.TELEGRAM
                or not route.get("authorized_user_id") or not route.get("binary")
                or not route.get("chat_id")):
            raise PermissionError("A private Telegram administrator route is required")
        metadata = route.get("metadata") or {}
        if metadata.get("thread_id") or route["adapter"] is adapter:
            raise PermissionError("A private administrator route is required")
        data["allowed_choices"] = ["once", "deny"]
        data["request_scoped_only"] = True
        description = str(data.get("description") or "")[:400]
        description += f"\nOrigin: platform=feishu, chat={chat_id}, requester={uid}"
        # Pass the full reviewed intent even to a renderer using the generic
        # command view. The exact arguments stay attached to the same request.
        send = route["adapter"].send_exec_approval(
            chat_id=route["chat_id"], command=review, session_key=key,
            description=description, metadata=metadata,
            request_id=str(data["request_id"]),
            authorized_user_id=route["authorized_user_id"], binary=True,
            title=route["title"], action_intent=intent,
        )
        future = asyncio.run_coroutine_threadsafe(send, loop)
        try:
            result = future.result(timeout=15)
        except Exception:
            future.cancel()
            raise RuntimeError("Administrator approval delivery failed") from None
        if result.success is not True:
            raise RuntimeError("Administrator approval delivery failed")

    session_token = approval.set_current_session_key(key)
    admin_token = approval.set_super_admin_context(False)
    turn_token = set_current_turn(TurnContext.from_source(
        source, turn_id=uuid.uuid4().hex, session_key=key, session_id="",
    ))
    approval.register_gateway_notify(key, notify)
    try:
        yield
    finally:
        approval.unregister_gateway_notify(key)
        reset_current_turn(turn_token)
        approval.reset_super_admin_context(admin_token)
        approval.reset_current_session_key(session_token)
