"""Scheduled source reads, memory refresh and one private digest. Never use Cron delivery routing."""

from __future__ import annotations

import asyncio
from contextvars import copy_context
from datetime import datetime, timedelta
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
import threading
import time

from agent.async_utils import safe_schedule_threadsafe
from agent.codex_environment import _private_directory
from agent.memory_workspace import LOCAL_OWNER, gateway_memory_principal
from agent.personal_docs import inbox, sync_daily
from agent.personal_memory import settings, suppressed
from agent.personal_okr import alert_keys, sync_okr
from gateway.config import Platform
from gateway.session import SessionSource
from marlow_cli.config import read_raw_config
from marlow_constants import get_marlow_home
from marlow_time import now
from utils import atomic_json_write, interprocess_file_lock

logger = logging.getLogger(__name__)


def _options(config):
    options = settings(config)
    if not options or not isinstance(options.get("lark_profile", ""), str):
        return {}
    mode = (
        str((config.get("memory") or {}).get("memory_write_mode", "")).strip().lower()
    )
    if (
        mode in {"none", "off", "read-only"}
        or options.get("feishu_enabled") is not True
    ):
        return {}
    return options


def _destination(config):
    """Use exactly one configured owner DM. Admin and home channels play no role."""
    if _options(config).get("notify_owner") is not True:
        return None
    routes = config["memory"].get("owner_gateway_routes")
    if (
        not isinstance(routes, list)
        or len(routes) != 1
        or not isinstance(routes[0], dict)
    ):
        return None
    route = routes[0]
    channel, user, chat = (route.get(k) for k in ("platform", "user_id", "chat_id"))
    if not all(
        isinstance(v, str) and v.strip() and v != "*" for v in (channel, user, chat)
    ):
        return None
    if (
        route.get("thread_id")
        or gateway_memory_principal(channel, user, chat_id=chat, owner_routes=routes)
        != LOCAL_OWNER
    ):
        return None
    return SessionSource(
        platform=Platform(channel), chat_id=chat, user_id=user, chat_type="dm"
    )


def _binding(profile, source):
    fields = [
        str(profile.absolute()),
        source.platform.value,
        source.user_id,
        source.chat_id,
    ]
    return sha256(json.dumps(fields).encode()).hexdigest()


def _file(profile, name):
    root = _private_directory(
        profile / "memory-workspaces" / LOCAL_OWNER / "notifications"
    )
    path = root / name
    if path.is_symlink():
        raise PermissionError("Unsafe notification state")
    return path


def verify_route(profile: Path, source: SessionSource, config: dict) -> bool:
    """Called only from /personal inbox after Gateway's authenticated owner check."""
    expected = _destination(config)
    if (
        expected is None
        or profile != get_marlow_home()
        or source.chat_type != "dm"
        or source.thread_id
        or source.is_bot
        or (source.metadata or {}).get("slack_channel_type") == "mpim"
        or _binding(profile, expected) != _binding(profile, source)
    ):
        return False
    atomic_json_write(
        _file(profile, "verified.json"), _binding(profile, source), mode=0o600
    )
    return True


def _verified(profile, source):
    path = _file(profile, "verified.json")
    return path.exists() and json.loads(path.read_text()) == _binding(profile, source)


def _record(profile, keys, outcome=None):
    """Reserve before dispatch. An unfinished reservation must never be replayed."""
    with interprocess_file_lock(_file(profile, "receipt.lock")):
        path = _file(profile, "receipts.json")
        receipts = json.loads(path.read_text()) if path.exists() else {}
        if outcome is None:
            keys = keys.difference(receipts)
        if keys:
            receipts.update(dict.fromkeys(keys, outcome or "unverified"))
            atomic_json_write(path, receipts, mode=0o600)
        return keys



def _schedule(config, source):
    opts = settings(config)
    mode = str((config.get("memory") or {}).get("memory_write_mode", "")).strip().lower()
    if not opts or mode in {"none", "off", "read-only"}:
        return None
    if source == "teams":
        if opts.get("shared_knowledge") is not True:
            return None
    elif not _options(config):
        return None
    plans = opts.get("schedules", {})
    if not isinstance(plans, dict) or source not in plans:
        return None
    plan = plans[source]
    if not isinstance(plan, dict) or set(plan) != {"sync", "organize"}:
        raise ValueError("Expected separate sync and organize schedules")
    return plan


def _latest_slot(current, spec):
    """Most recent local wall-clock slot, even after sleep across midnight."""
    if not isinstance(spec, dict):
        raise ValueError("Invalid schedule")
    at, every = spec.get("at"), spec.get("every_minutes")
    if not isinstance(at, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", at):
        raise ValueError("Expected a 24-hour time")
    if type(every) is not int or not 5 <= every <= 1440 or 1440 % every:
        raise ValueError("Invalid schedule interval")
    hour, minute = map(int, at.split(":"))
    anchor = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    period = timedelta(minutes=every)
    return anchor + ((current - anchor) // period) * period


def _pending(path, current, plan):
    receipts = json.loads(path.read_text()) if path.exists() else {}
    pending = {}
    for task in ("sync", "organize"):
        slot = _latest_slot(current, plan[task])
        previous = receipts.get(task, receipts.get("start_after"))
        if previous is None:
            if slot.date() != current.date():
                continue
        elif slot <= datetime.fromisoformat(previous):
            continue
        pending[task] = slot
    return receipts, pending


class DailyFollowups:
    """One lightweight trigger per Gateway ticker, with a separate bounded worker."""

    def __init__(self, stop_event, adapters, loop, *, authorize=None):
        self.profile = get_marlow_home()
        self.stop = stop_event
        self.adapters = adapters
        self.loop = loop
        self.authorize = authorize
        self.worker = None
        self._ran = None
        self._workers = {}
        self._retry_at = {}

    def _enabled(self, lark_profile, *, okr=False):
        if self.stop.is_set() or get_marlow_home() != self.profile:
            return False
        opts = _options(read_raw_config())
        return (
            bool(opts)
            and opts.get("lark_profile", "") == lark_profile
            and (not okr or opts.get("okr_enabled") is True)
        )

    def tick(self):
        if self.stop.is_set() or self.profile != get_marlow_home():
            return
        config, current = read_raw_config(), now()
        plans = settings(config).get("schedules", {})
        for source in ("teams", "feishu"):
            worker = self._workers.get(source)
            if (worker and worker.is_alive()) or time.monotonic() < self._retry_at.get(source, 0):
                continue
            try:
                plan = _schedule(config, source)
                if plan is None:
                    continue
                path = _file(self.profile, f"schedule-{source}.json")
                if not _pending(path, current, plan)[1]:
                    continue
                worker = threading.Thread(
                    target=copy_context().run,
                    args=(self._scheduled, source, plan, path, current),
                    name=f"{source}-memory", daemon=True,
                )
                worker.start()
                self._workers[source] = worker
            except Exception:
                self._retry(source)
        # Profiles without an explicit Feishu schedule retain the daily trigger.
        if not isinstance(plans, dict) or "feishu" in plans:
            return
        opts = _options(config)
        if not opts or (self.worker and self.worker.is_alive()):
            return
        hour = opts.get("sync_hour", 8)
        if (
            type(hour) is not int
            or not 0 <= hour <= current.hour
            or self._ran == current.date()
        ):
            return
        ctx = copy_context()
        self.worker = threading.Thread(
            target=ctx.run,
            args=(self._run, current.date(), opts.get("lark_profile", "")),
            name="personal-followups",
            daemon=True,
        )
        self.worker.start()

    def _retry(self, source):
        self._retry_at[source] = time.monotonic() + 300
        logger.warning("%s memory task incomplete; retry in five minutes", source)

    def _scheduled(self, source, plan, path, current):
        def authorized():
            return (not self.stop.is_set() and get_marlow_home() == self.profile
                    and _schedule(read_raw_config(), source) == plan)

        try:
            with interprocess_file_lock(_file(self.profile, f"schedule-{source}.lock")):
                receipts, pending = _pending(path, current, plan)
                # At a shared boundary (including wake-up), sync completes first.
                for task, slot in pending.items():
                    if not authorized():
                        return
                    if source == "teams":
                        if task == "sync":
                            from agent.teams_sync import sync
                            report = sync(self.profile, authorized=authorized)
                        else:
                            from agent.teams_digest import organize
                            report = organize(self.profile, until=slot, authorized=authorized)
                        ok = report["status"] in {"ok", "skipped"}
                    else:
                        opts = _options(read_raw_config())
                        lark = opts.get("lark_profile", "")
                        okr = opts.get("okr_enabled") is True
                        if task == "sync":
                            docs_ok = self._sync(lark, force=True, guard=authorized)
                            okr_ok = not okr or self._sync(lark, okr=True, force=True, guard=authorized)
                            ok = docs_ok and okr_ok
                            # A single unavailable Feishu source must not suppress
                            # a due private reminder from the healthy one. Its
                            # separate delivery receipt keeps retries idempotent.
                            if (not ok and "organize" in pending and authorized()
                                    and (docs_ok or (okr and okr_ok))):
                                self._organize(lark, docs_ok, okr and okr_ok)
                        else:
                            ok = self._organize(lark, True, okr)
                    if not ok:
                        self._retry(source)
                        return
                    if not authorized():
                        return
                    receipts[task] = slot.isoformat()
                    atomic_json_write(path, receipts, mode=0o600)
                    logger.info("%s memory %s completed for %s", source, task, slot.isoformat())
        except Exception:
            self._retry(source)

    def _sync(self, lark_profile, *, okr=False, force=False, guard=None):
        """A failed or busy source must not prevent the other check or its digest."""
        try:
            if not self._enabled(lark_profile, okr=okr):
                return False
            sync = sync_okr if okr else sync_daily
            report = sync(
                self.profile,
                lark_profile=lark_profile,
                authorized=lambda: self._enabled(lark_profile, okr=okr) and (guard is None or guard()),
                **({"force": True} if force else {}),
            )
            if report["status"] in {"busy", "cancelled"}:
                self._ran = None
                return False
            if report["status"] in {"ok", "skipped", "partial"}:
                return True
        except Exception:
            # Provider errors can include private account or source information.
            pass
        logger.warning("Personal %s sync unavailable", "OKR" if okr else "document")
        return False

    def _run(self, day, lark_profile):
        self._ran = day
        docs = self._sync(lark_profile)
        okr = self._sync(lark_profile, okr=True)
        self._organize(lark_profile, docs, okr)

    def _organize(self, lark_profile, docs, okr):
        try:
            if not self._enabled(lark_profile):
                return False
            from agent.personal_twin import refresh
            refreshed = refresh(self.profile)
            if self.loop and (docs or okr) and self._enabled(lark_profile):
                future = safe_schedule_threadsafe(
                    self.notify(lark_profile, docs=docs, okr=okr), self.loop
                )
                if future:
                    try:
                        future.result(timeout=120)
                    except TimeoutError:
                        future.cancel()
                        logger.warning("Private digest delivery needs verification")
            return refreshed or _options(read_raw_config()).get("twin_enabled") is not True
        except Exception:
            # Do not echo private document titles, account metadata, or provider errors.
            logger.warning("Personal follow-up check did not complete")
            return False

    def _due(self, lark_profile, docs, okr):
        keys = set()
        if docs:
            try:
                rows = inbox(
                    self.profile,
                    lark_profile=lark_profile,
                    suppressed=suppressed(self.profile),
                )
                keys = {
                    f"{r['id']}:{r['version']}" for r in rows if r["status"] == "due"
                }
            except Exception:
                logger.warning("Private document digest unavailable")
        if okr and self._enabled(lark_profile, okr=True):
            try:
                keys.update(alert_keys(self.profile, lark_profile=lark_profile))
            except Exception:
                logger.warning("Private OKR digest unavailable")
        return keys

    def _target(self, lark_profile):
        if not self.authorize or not self.adapters or not self._enabled(lark_profile):
            return None
        source = _destination(read_raw_config())
        if (
            not source
            or not _verified(self.profile, source)
            or self.authorize(source) is not True
        ):
            return None
        adapter = self.adapters.get(source.platform)
        if adapter:
            return adapter, source.chat_id, _binding(self.profile, source)

    async def notify(self, lark_profile, *, docs=True, okr=True):
        target = self._target(lark_profile)
        if not target:
            return
        due = await asyncio.to_thread(self._due, lark_profile, docs, okr)
        if not due:
            return
        reserved = await asyncio.to_thread(_record, self.profile, due)
        if not reserved:
            return
        active = reserved & await asyncio.to_thread(self._due, lark_profile, docs, okr)
        risks = {key for key in active if key.startswith("okr:")}
        if self._target(lark_profile) != target:
            active.clear()
        elif risks and not self._enabled(lark_profile, okr=True):
            active -= risks
        try:
            if not active:
                return
            lines = []
            if count := len(active - risks):
                lines.append(f"有 {count} 项跟进已到期。请用 /personal inbox 查看。")
            if count := len(active & risks):
                lines.append(f"有 {count} 项 OKR 需要关注。请用 /personal okr 查看。")
            adapter, chat_id, _ = target
            result = await adapter.send(
                chat_id=chat_id,
                content="\n".join(lines),
            )
        except Exception:
            logger.warning("Private digest delivery needs verification")
            return
        finally:
            if reserved != active:
                await asyncio.to_thread(
                    _record, self.profile, reserved - active, "withdrawn"
                )
        if result.success:
            await asyncio.to_thread(_record, self.profile, active, "delivered")
