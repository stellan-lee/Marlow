"""Reconcile a local Feishu export without starting models or posting messages."""

from __future__ import annotations

import asyncio
import logging
import sqlite3

from .ledger import discard_dependencies, index_for

log = logging.getLogger(__name__)


def synchronize(runtime, check=False):
    if not runtime.settings.current():
        raise PermissionError("配置已变化，请先重启。")
    idx = index_for(runtime.settings)
    if check:
        return {"最近有效记录（最多 5 条）": len(idx.recent(5))}
    result = idx.sync()
    # No engine transaction while loading or building the full-text index.
    with runtime.session() as mem, mem.atomic():
        if not runtime.settings.current():
            raise PermissionError("配置已变化，请先重启。")
        links = mem.db.execute("SELECT family,ref,revision FROM twin_links").fetchall()
        current = idx.valid_links([(ref, rev) for _, ref, rev in links])
        expired = [
            (family, ref) for family, ref, rev in links if (ref, rev) not in current
        ]
        for family, _ in expired:
            mem.forget(family, expected_generation=mem.generation)
            mem.db.execute("DELETE FROM twin_links WHERE family=?", (family,))
        if expired:
            discard_dependencies(mem, memory=True, sources={ref for _, ref in expired})
        result["lessons_withdrawn"] = len(expired)
    return result


async def refresh(runtime, stop: asyncio.Event):
    """Only scheduled when an operator configures an interval. No late catch-up."""
    seconds = runtime.settings.sync_seconds
    while seconds and not stop.is_set():
        try:
            if not runtime.settings.current():
                return
            await asyncio.to_thread(synchronize, runtime)
        except (sqlite3.Error, ValueError, OSError):
            # A changed or stale export cannot be read using a past good signature.
            log.warning(
                "Twin index refresh unavailable. Check the local export with twin sync."
            )
        try:
            await asyncio.wait_for(stop.wait(), timeout=seconds)
        except TimeoutError:
            continue
