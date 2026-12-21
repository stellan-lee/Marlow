"""Scoped time limits for the owner's private Telegram assistant."""

import math

from agent.memory_workspace import LOCAL_OWNER
from agent.personal_memory import settings


def _seconds(value, default, *, allow_zero=False):
    try:
        seconds = float(value)
    except (ValueError, TypeError, OverflowError):
        return default
    if allow_zero and seconds == 0:
        return 0
    return seconds if math.isfinite(seconds) and seconds >= 1 else default


def owner_turn_timeout(config, runtime_config):
    """Replace the implicit Codex default only. Explicit limits remain ceilings."""
    from marlow_cli.config import read_raw_config

    current = float(runtime_config.get("turn_timeout", 600))
    prefs = settings(config)
    if not prefs:
        return current
    limit = min(3600, _seconds(prefs.get("telegram_turn_timeout"), 3600))
    if current != 600:
        return min(limit, current)
    # The merged config cannot distinguish a configured 600 from the default.
    raw = read_raw_config().get("runtime")
    codex = raw.get("codex") if isinstance(raw, dict) else None
    if isinstance(codex, dict) and "turn_timeout" in codex:
        return min(limit, current)
    return limit


def owner_reminder_seconds(config, principal, platform_key, source):
    """None selects the ordinary gateway schedule. Zero mutes reminders."""
    if (
        principal != LOCAL_OWNER
        or platform_key != "telegram"
        or source.chat_type != "dm"
        or source.thread_id
    ):
        return None
    prefs = settings(config)
    if not prefs:
        return None
    return _seconds(prefs.get("telegram_reminder_seconds"), 900, allow_zero=True)
