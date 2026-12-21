"""Owner-only bridge. Source files decide what is visible; Twin ranks it and supplies judgments."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import logging
import re

from agent import personal_memory as pm
from agent.memory_workspace import LOCAL_OWNER
from marlow_constants import get_marlow_home
from utils import interprocess_file_lock

logger = logging.getLogger(__name__)


@dataclass
class Recall:
    visible: tuple = field(default_factory=lambda: ({}, ""))
    okr: dict = field(default_factory=dict)
    notes: dict = field(default_factory=dict)
    evidence: dict = field(default_factory=dict)
    okr_match: bool = False
    rules: list = field(default_factory=list)
    revision: str = "unavailable"


def _config(profile):
    from marlow_twin.config import load

    root = profile / "profiles" / "owner-twin"
    if root.resolve() != root or not (root / "twin.json").is_file():
        raise PermissionError("Missing private Twin profile")
    cfg = load(root)
    if cfg.owner != LOCAL_OWNER or cfg.guests or cfg.model != "offline":
        raise PermissionError("Private Twin profile required")
    return cfg


def _records(doc, result):
    from agent.personal_okr import _period

    records = {}
    for row in doc["notes"]:
        if pm._safe(row["text"]):
            records["note:" + row["id"]] = (row["project"], "message", row["text"])
    # Never index raw file contents, URLs, or team account IDs. Preserve
    # external attribution for both the source quote and its paraphrase.
    for token, row in result.visible[0].items():
        key = "doc:" + sha256(token.encode()).hexdigest()
        if not row["facts"] and not row.get("facts_filtered") and row["source"]:
            records[key] = ("", "quote", row["source"])
        for idx, fact in enumerate(row["facts"]):
            for kind, name in (("quote", "evidence"), ("model", "summary")):
                body = (row["source"] + "\n" + fact[name]).strip()
                if body:
                    records[f"{key}:{idx}:{kind}"] = ("", kind, body)
    for person in result.okr.get("team", []):
        for cycle in person["cycles"]:
            for item in cycle["rows"]:
                text = f"{person['name']} · {_period(cycle)} · {item['label']} {item['title']}"
                records["okr:" + sha256(text.encode()).hexdigest()] = (
                    "",
                    "quote",
                    text,
                )
    return {k: v for k, v in records.items() if pm._safe(v[2]) and "\0" not in v[2]}


def _enabled(profile, prefs, *, write):
    from marlow_cli.config import read_raw_config
    from marlow_cli.personal import _writable

    cfg = read_raw_config()
    active = pm.settings(cfg)
    return (
        get_marlow_home() == profile
        and active.get("twin_enabled") is True
        and all(
            active.get(k, default) == prefs.get(k, default)
            for k, default in (
                ("feishu_enabled", False),
                ("okr_enabled", False),
                ("lark_profile", ""),
            )
        )
        and (not write or _writable(cfg))
    )


def retrieve(profile, prefs, doc, query, project, *, writable):
    """Use one authorized version for both Engine search and citation rendering."""
    from agent import personal_docs, personal_okr
    from marlow_twin.personal import snapshot

    result = Recall()
    if not _enabled(profile, prefs, write=writable):
        return result
    if prefs.get("feishu_enabled") is True:
        lark = prefs.get("lark_profile", "")
        result.visible = personal_docs._visible(profile, lark, doc["suppressed"])
        if prefs.get("okr_enabled") is True:
            result.okr = personal_okr._visible(profile, lark)
    try:
        cfg = _config(profile)
        if not _enabled(profile, prefs, write=writable):
            return Recall()
        hits, cards, version = snapshot(
            cfg, _records(doc, result), query, project, writable=writable
        )
        if not cfg.current() or not _enabled(profile, prefs, write=writable):
            return Recall()
        for index, key in enumerate(hits):
            if key.startswith("note:"):
                result.notes[key[5:]] = index
            elif key.startswith("doc:"):
                _, token, *tail = key.split(":")
                result.evidence.setdefault(
                    (token, int(tail[0]) if tail else None), index
                )
            elif key.startswith("okr:") and index < 3 and len(pm._terms(query)) >= 2:
                result.okr_match = True
        if all(pm._safe(value) for card in cards for value in card.values()):
            result.rules = cards
            result.revision = version
    except Exception:
        # No prior engine hits on failure. The host may still use its current,
        # independently validated notes and Feishu snapshot.
        logger.warning("Private Twin recall unavailable")
    return result


def refresh(profile):
    """Reconcile on scheduled updates and local controls, even without a chat."""
    from marlow_cli.config import read_raw_config

    try:
        prefs = pm.settings(read_raw_config())
        if prefs.get("twin_enabled") is not True or not _enabled(
            profile, prefs, write=True
        ):
            return False
        path = pm._path(profile)
        with interprocess_file_lock(path.with_suffix(".lock")):
            result = retrieve(
                profile, prefs, pm._read(path), "", "default", writable=True
            )
        return result.revision != "unavailable"
    except Exception:
        logger.warning("Private Twin source refresh unavailable")
        return False


def local_preview(agent, text):
    """An owner-only local preview has its own route, separate from Telegram cards."""
    prefs = pm.settings(agent.config)
    if (
        prefs.get("twin_enabled") is not True
        or not agent._memory_access[1]
        or agent._memory_access[0] != LOCAL_OWNER
        or not isinstance(text, str)
    ):
        return None
    rule = pm.is_twin_rule(text)
    if not rule and not re.fullmatch(r"确认 [a-f0-9]{6}|取消", text.strip()):
        return None
    from gateway.owner_twin import _Codex
    from marlow_twin.runtime import Runtime
    from marlow_twin.config import digest

    try:
        cfg = _config(agent.profile)

        def current():
            return (
                cfg.current()
                and not agent._interrupt_requested
                and not agent._closed
                and _enabled(agent.profile, prefs, write=True)
            )

        if not current():
            return None
        rt = Runtime(cfg, provider=_Codex(agent.profile, current))
        route = "personal-local:" + digest(agent.platform, agent.session_id)
        expected = None
        if not rule:
            card = rt.preview_for(cfg.owner, route, receipt="local-return")
            if not card or card[0] not in ("lesson", "lessons"):
                return None if text.strip() == "取消" else "本次会话没有可确认的判断。"
            expected = card[2]
        command = (
            "教我 " + re.sub(r"^教我[ ：:]+", "", text.strip())
            if rule
            else text.strip()
        )
        if current():
            return rt.local(
                command, route=route, automatic_lesson=rule, expected_preview=expected
            )
    except Exception:
        logger.warning("Local Twin preview unavailable")
    return "暂时无法核对这条判断，请稍后查看记忆。"
