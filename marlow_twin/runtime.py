"""Ingress, a bounded planning step, conditional commit, and a single-use outbox."""

from __future__ import annotations

import json
import os
import time
import unicodedata
import uuid
from contextlib import contextmanager

from . import dialogue
from .config import Settings, digest, prepare_database
from .context import Capacity, Incomplete
from .ledger import Reject, Turn, Work, schema
from .index_source import IndexUnavailable
from .memory import AudienceDenied, Memory, MemoryConflict
from .provider import ProviderError, Responses

_STALE = "依据、权限或版本有变化。请核对最新状态后再试，先前的草稿未发送。"
_INVALID = "没有执行这次操作。请核对编号、条件和授权，发「帮助」看示例。"


def _message(text: str) -> str:
    if not isinstance(text, str) or not text.strip():
        return "/text_only"
    if len(text) > 8000:
        return "/text_limit"
    if any(
        (unicodedata.category(c) in ("Cc", "Cs") and c not in "\n\t")
        or unicodedata.bidirectional(c)
        in {"RLO", "LRO", "RLE", "LRE", "PDF", "RLI", "LRI", "FSI", "PDI"}
        for c in text.replace("\r\n", "\n")
    ):
        return "/text_only"
    return text.replace("\r\n", "\n").strip()


class Runtime:
    """The trusted host supplies principals and routes. Never expose to tools."""

    def __init__(self, settings: Settings, *, provider=None, clock=time.time):
        self.settings = settings
        self.clock = clock
        self.provider = provider
        self.path = prepare_database(settings)
        with self.session() as memory, memory.atomic():
            schema(memory)

    @contextmanager
    def session(self):
        cfg = self.settings
        with Memory(self.path, cfg.owner, cfg.project, clock=self.clock) as memory:
            yield memory

    def _complete(self, turn, **kwargs):
        if self.provider is None and self.settings.model == "offline":
            raise ProviderError("offline")
        model = self.provider or Responses(
            self.settings.model, os.environ.get("MARLOW_TWIN_API_KEY", "")
        )
        if not self.settings.current() or not turn.valid(turn.stamp_at_read):
            raise Incomplete
        try:
            return model.complete(**kwargs)
        finally:
            if usage := getattr(model, "last_usage", None):
                turn.usage.append(usage)

    def accept(self, principal: str, route: str, message_id: str, text: str,
               *, replace_interrupted: bool = False):
        if not self.settings.current():
            raise PermissionError("Profile changed")
        if not all(
            isinstance(k, str) and k.strip() and len(k) <= 512
            for k in (route, message_id)
        ):
            raise ValueError("Missing message identity")
        token = digest(self.settings.identity(principal), route, message_id)
        body = _message(text)
        value = digest(token, body)
        with self.session() as mem, mem.atomic():
            db, now = mem.db, mem.now()
            prior = db.execute(
                "SELECT content_hash FROM twin_turns WHERE token=?", (token,)
            ).fetchone()
            if prior:
                if value != prior[0]:
                    raise MemoryConflict("Message identity reused with new body")
                return None
            if replace_interrupted:
                # Only for a serialized command host. An abandoned reply must
                # neither replay nor block the next distinct owner command.
                db.execute(
                    """UPDATE twin_turns SET state='cancelled',body=NULL,stamp=NULL
                       WHERE actor=? AND route=? AND state IN ('accepted','ready')""",
                    (principal, route),
                )
            if (
                route == "local"
                and db.execute(
                    "SELECT 1 FROM twin_turns WHERE actor=? AND route='local' AND state IN ('accepted','ready')",
                    (principal,),
                ).fetchone()
            ):
                raise ValueError(
                    f"上次本机请求仍待处理。运行 {self.settings.command} recover"
                    + (
                        f" --as-guest {principal}"
                        if principal != self.settings.owner
                        else ""
                    )
                    + " 取回，或加 --discard 放弃。"
                )
            db.execute("DELETE FROM twin_previews WHERE expires<=?", (now,))
            db.execute(
                "UPDATE twin_cases SET reply=NULL WHERE reply IS NOT NULL AND reply_until<=?",
                (now,),
            )
            db.execute(
                """INSERT INTO twin_turns(
                token,actor,route,fingerprint,content_hash,received,state,body,updated)
                VALUES(?,?,?,?,?,?,'accepted',?,?)""",
                (
                    token,
                    principal,
                    route,
                    self.settings.fingerprint,
                    value,
                    now,
                    body,
                    now,
                ),
            )
            return token

    def pending(self):
        with self.session() as mem, mem.atomic():
            if not self.settings.current():
                raise PermissionError("Profile changed")
            mem.db.execute(
                """UPDATE twin_turns SET state='cancelled',body=NULL,stamp=NULL
                WHERE state IN ('accepted','ready') AND fingerprint<>?""",
                (self.settings.fingerprint,),
            )
            return [
                tuple(r)
                for r in mem.db.execute(
                    "SELECT token,actor,route FROM twin_turns WHERE state IN ('accepted','ready') ORDER BY seq"
                )
            ]

    @staticmethod
    def _ready(t, reply):
        if (
            not isinstance(reply, str)
            or _message(reply) in ("/text_only", "/text_limit")
            or len(reply.encode("utf-16-le")) > 7000
        ):
            raise Reject("内容较长，未执行本次操作。请改用更短的内容或缩小范围。")
        if t.settings.gateway and t.row["route"] != "local":
            from .gateway import delivery_text

            sealed = delivery_text(t.settings.gateway["platform"], reply)
            if sealed != reply:
                raise Reject(sealed)
        t.db.execute(
            """UPDATE twin_turns SET state='ready',body=?,updated=?,stamp=?,
                      result=?,work_id=?,usage=?,checks=? WHERE token=? AND state='accepted'""",
            (
                reply,
                t.now(),
                t.stamp(),
                t.result,
                t.work_id,
                json.dumps(t.usage),
                json.dumps(t.checks),
                t.token,
            ),
        )

    @staticmethod
    def _failure(t, exc):
        t.depends.clear()
        t.links.clear()
        t.coverage = None
        t.result = "rejected"
        if isinstance(exc, Reject):
            message = str(exc)
        elif isinstance(exc, AudienceDenied):
            message = "该读者不在原教学允许的范围，或绑定已变更。请核实读者后另行撰写可共享的做法。原判断保持不变。"
        elif isinstance(exc, IndexUnavailable):
            message = "暂时无法核对飞书依据。请在本机运行 marlow twin sync 并检查授权。"
        elif isinstance(exc, MemoryConflict):
            message = _STALE
        else:
            message = _INVALID
        Runtime._ready(t, message)

    def preview_for(self, principal, route, *, token=None, receipt=None, allow_automatic=True):
        """Bind a preview to its outgoing turn or to a verified delivery receipt."""
        actor = self.settings.identity(principal)
        with self.session() as mem, mem.atomic():
            item = mem.db.execute(
                "SELECT * FROM twin_previews WHERE scope=? AND expires>?",
                (digest(actor, route), mem.now()),
            ).fetchone()
            if not item:
                return None
            # Earlier teaching previews already stored their originating event.
            origin = json.loads(item["stamp"]).get("origin")
            if not origin and item["action"] in ("lesson", "lessons"):
                origin = json.loads(item["data"]).get("event")
            row = mem.db.execute(
                "SELECT * FROM twin_turns WHERE token=? AND actor=? AND route=? AND fingerprint=?",
                (origin, principal, route, self.settings.fingerprint),
            ).fetchone()
            if not row or not Turn(self.settings, mem, dict(row)).valid(item["stamp"]):
                return None
            if row["result"] == "automatic_lesson" and not allow_automatic:
                return None
            if token is not None:
                if token != origin or row["state"] != "sending":
                    return None
            elif not receipt or row["state"] != "sent" or row["receipt"] != receipt:
                return None
            return item["action"], item["code"], digest(dict(item))[:32]

    @staticmethod
    def _start_automatic_lesson(t):
        if not t.owner or not t.row["body"].startswith("教我 "):
            raise PermissionError
        pending = t.one(
            "SELECT stamp FROM twin_previews WHERE scope=? AND expires>?", t.scope, t.now()
        )
        if pending and t.valid(pending["stamp"]):
            raise Reject("请先确认或取消上一张卡片，再发这条判断。")
        t.result = "automatic_lesson"

    def process(self, token: str, *, expected_preview=None, automatic_lesson=False):
        with self.session() as mem:
            with mem.atomic():
                row = mem.db.execute(
                    "SELECT * FROM twin_turns WHERE token=? AND state='accepted'",
                    (token,),
                ).fetchone()
                if not row:
                    return
                if (
                    row["fingerprint"] != self.settings.fingerprint
                    or not self.settings.current()
                ):
                    mem.db.execute(
                        "UPDATE twin_turns SET state='cancelled',body=NULL WHERE token=?",
                        (token,),
                    )
                    return
                t = Turn(self.settings, mem, dict(row))
                if t.one(
                    """SELECT 1 FROM twin_turns WHERE actor=? AND route=? AND seq<?
                            AND state IN ('accepted','ready') LIMIT 1""",
                    t.actor,
                    row["route"],
                    row["seq"],
                ):
                    raise MemoryConflict("Process earlier messages first")
                try:
                    with mem.atomic():
                        if automatic_lesson:
                            self._start_automatic_lesson(t)
                        if expected_preview is not None:
                            # Recheck both decisions inside the write transaction.
                            # Plain cancellation otherwise clears the newest preview.
                            item = t.one("SELECT * FROM twin_previews WHERE scope=?", t.scope)
                            if (not item or item["expires"] <= t.now()
                                    or digest(dict(item))[:32] != expected_preview
                                    or not t.valid(item["stamp"])):
                                raise Reject("这张卡片已失效，请使用最新预览。")
                        plan = dialogue.dispatch(
                            t, lambda **kwargs: self._complete(t, **kwargs)
                        )
                        if not isinstance(plan, Work):
                            self._ready(t, plan)
                            return
                        stamp = t.stamp()
                        t.stamp_at_read = stamp
                except (ValueError, PermissionError) as exc:
                    self._failure(t, exc)
                    return
            # No write lock or partial answer crosses the model boundary.
            error = None
            try:
                if not t.valid(stamp):
                    raise Incomplete
                result = plan.infer()
            except ProviderError as exc:
                error = (
                    "本机离线模式。可发「教我 条件 | 做法 | 原因」。使用模型请先配置 twin.json 中的 model 和独立密钥。"
                    if t.owner and exc.code == "offline"
                    else "模型尚未配置。请在档案里设置 MARLOW_TWIN_API_KEY。"
                    if t.owner and exc.code == "config"
                    else "模型暂不可用，请稍后重试。"
                )
            except Capacity:
                error = (
                    "当前材料超出一次能核对的范围。请精简背景，或用「记忆」查看并暂停不再适用的判断。"
                    if t.owner
                    else "这次材料较多，没能完整核对。请拆成一个具体问题，或发「转交」。"
                )
            except (ValueError, PermissionError):
                error = "这次未能核对完整依据。请补充必要背景或缩小问题范围。"
            with mem.atomic():
                if not t.one(
                    "SELECT 1 FROM twin_turns WHERE token=? AND state='accepted'", token
                ):
                    return
                try:
                    with mem.atomic():
                        if not t.valid(stamp):
                            raise MemoryConflict
                        if automatic_lesson:
                            self._start_automatic_lesson(t)
                        if error:
                            if not plan.fail:
                                raise Reject(error)
                            reply = plan.fail(error)
                        else:
                            reply = plan.commit(result)
                        self._ready(t, reply)
                except (ValueError, PermissionError) as exc:
                    # Do not drop a new guest request from the denominator if an
                    # operator changed a release while the model was answering.
                    if (
                        plan.fail
                        and t.pilot
                        and self.settings.current()
                        and all(
                            t._revision(code) is not None
                            for code in json.loads(stamp)["cases"]
                        )
                    ):
                        t.depends.clear()
                        t.coverage = None
                        t.checks = ()
                        t.links.clear()
                        self._ready(
                            t,
                            plan.fail(
                                _STALE
                                if isinstance(exc, MemoryConflict)
                                else "请缩短问题后重试。"
                            ),
                        )
                    else:
                        self._failure(t, exc)

    def claim(self, token: str):
        """Return a body once. Crashing after this point requires reconciliation."""
        with self.session() as mem, mem.atomic():
            row = mem.db.execute(
                "SELECT * FROM twin_turns WHERE token=? AND state='ready'", (token,)
            ).fetchone()
            if not row:
                return None
            if (
                row["fingerprint"] != self.settings.fingerprint
                or not self.settings.current()
            ):
                mem.db.execute(
                    "UPDATE twin_turns SET state='cancelled',body=NULL WHERE token=?",
                    (token,),
                )
                return None
            t = Turn(self.settings, mem, dict(row))
            text = (
                row["body"]
                if t.valid(row["stamp"]) and mem.now() - row["updated"] < 600
                else _STALE
            )
            mem.db.execute(
                """UPDATE twin_turns SET state='sending',body=NULL,updated=?,stamp=NULL,
                             result=? WHERE token=?""",
                (mem.now(), "stale" if text == _STALE else row["result"], token),
            )
            return text

    def finish(self, token: str, receipt: str | None):
        state, ack = ("sent", str(receipt)[:512]) if receipt else ("unknown", None)
        with self.session() as mem, mem.atomic():
            if not mem.db.execute(
                "UPDATE twin_turns SET state=?,receipt=?,updated=? WHERE token=? AND state='sending'",
                (state, ack, mem.now(), token),
            ).rowcount:
                raise MemoryConflict("Not in delivery")

    def recover(self, guest=None, *, discard=False):
        if guest is not None and guest not in self.settings.guests:
            raise ValueError("没有该读者。")
        actor = guest or self.settings.owner
        with self.session() as mem, mem.atomic():
            item = mem.db.execute(
                """SELECT token,fingerprint FROM twin_turns
                WHERE actor=? AND route='local' AND state IN ('accepted','ready')
                ORDER BY seq LIMIT 1""",
                (actor,),
            ).fetchone()
            if not item:
                return "本机没有待恢复的请求。"
            token = item["token"]
            if discard or item["fingerprint"] != self.settings.fingerprint:
                mem.db.execute(
                    "UPDATE twin_turns SET state='cancelled',body=NULL,stamp=NULL WHERE token=?",
                    (token,),
                )
                return "已放弃本机待处理请求或回执。已提交的更改保持不变。"
        return self._read_local(token)

    def local(self, text, *, principal=None, route="local", message_id=None,
              automatic_lesson=False, expected_preview=None):
        actor = self.settings.owner if principal is None else principal
        token = self.accept(actor, route, message_id or uuid.uuid4().hex, text)
        if not token:
            return ""
        return self._read_local(token, automatic_lesson=automatic_lesson,
                                expected_preview=expected_preview)

    def _read_local(self, token, *, automatic_lesson=False, expected_preview=None):
        self.process(token, automatic_lesson=automatic_lesson, expected_preview=expected_preview)
        body = self.claim(token)
        if body is not None:
            self.finish(token, "local-return")
        return body or ""
