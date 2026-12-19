"""Host-only interface to a profile's real Marlow Memory Engine.

The engine is authoritative for lessons, source history, corrections and
release grants. Do not expose this object, its SQL connection, or any method
accepting an identity to the model. None as a reader means authenticated owner.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import unicodedata
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from . import memory_backend as backend
from .memory_backend import EngineUnavailable, MemoryConflict

__all__ = ["AudienceDenied", "Card", "EngineUnavailable", "Memory", "MemoryConflict"]

_TASK = "marlow.twin.render"
_PURPOSE = "marlow.twin.review"


class AudienceDenied(PermissionError):
    """One or more sources exclude the requested audience."""


@dataclass(frozen=True, slots=True)
class Card:
    key: str
    when: str
    unless: str
    text: str
    question: str = ""
    why: str = ""
    family: str = ""
    version: int = 0
    paused: bool = False
    corrections: int = 0
    audience: tuple[str, ...] = ()
    expires: int = 0
    imported: bool = False
    public_text: str = ""


def _digest(*parts) -> str:
    body = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _check(value: str, limit: int = 300) -> None:
    if not isinstance(value, str) or not value.strip() or "\x00" in value or len(value) > limit:
        raise ValueError("Invalid memory field")


def _identity(value: str) -> None:
    _check(value)
    if value != value.strip() or value == "*":
        raise ValueError("A specific identity is required")


def _audience(principals: Sequence[str], owner: str) -> tuple[str, ...]:
    if not isinstance(principals, (list, tuple)):
        raise ValueError("Expected an explicit list of readers")
    for principal in principals:
        _identity(principal)
        if principal == owner:
            raise ValueError("Owner cannot be a guest")
    return tuple(sorted(set(principals)))


def _normalized(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _predicate(conditions: dict) -> str:
    """A legacy conjunction must retain all fields, values and negations."""
    parts = []
    for field, value in sorted(conditions.items()):
        if type(value) is bool:
            parts.append(f"「{field}」" + ("成立" if value else "不成立"))
        else:
            parts.append(f"「{field}」等于 " + json.dumps(value, ensure_ascii=False))
    return " 且 ".join(parts)


def _test(project, family, *, positive=True, example=None):
    """Verify the render boundary. Semantics require separate human review."""
    context = {"card": family if positive else "other"}
    if example:
        context["example"] = example
    return {
        "task": _TASK,
        "project": project,
        "context": context,
        "expected": "advance" if positive else "skip",
    }


class Memory:
    """One owner/project per instance and one connection per worker thread."""

    def __init__(
        self,
        path: str | os.PathLike,
        owner: str,
        project: str,
        *,
        clock: Callable[[], float] = time.time,
    ):
        _identity(owner)
        _identity(project)
        self.owner, self.project = owner, project
        self._package = backend.load_engine()
        self._engine = backend.connect(self._package, path, owner, clock)
        self.db: sqlite3.Connection = self._engine.db

    def __enter__(self) -> Memory:
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        self._engine.close()

    def now(self) -> int:
        return self._engine.now()

    @property
    def generation(self) -> int:
        return self._engine.generation

    @contextmanager
    def atomic(self, *, write: bool = True):
        """Host mutations and MME API calls can commit as a single unit."""
        try:
            with self._engine.tx(write):
                yield
        except self._package.Conflict as exc:
            raise MemoryConflict("Memory changed or a prior test no longer holds") from exc

    def _expect(self, expected_generation: int) -> None:
        if type(expected_generation) is not int or self.generation != expected_generation:
            raise MemoryConflict("Review the current memory before continuing")

    def _grants(self, guest: str | None, now: int):
        if guest is not None:
            _identity(guest)
            if guest == self.owner:
                raise PermissionError("Use the owner route")
        for r in backend.publications(self.db, self.project, _PURPOSE, now, guest):
            audience = tuple(json.loads(r["audience"]))
            if guest is not None and guest not in audience:
                continue
            # Restrict the projection to the exact owner-reviewed contract.
            stamp = _digest(
                self.project,
                r["family"],
                r["version"],
                audience,
                r["expires"],
                r["condition"],
                r["exception"],
                r["summary"],
                r["question"],
            )
            if stamp != r["digest"].partition(".")[2]:
                raise MemoryConflict("Publication no longer matches approval")
            yield r, audience

    def _conditions(self, rule: dict, version: int) -> tuple[str, str]:
        if rule["task"] == _TASK:
            when, unless = json.loads(rule["origin"])
            return when, unless
        if rule.get("origin") and rule["family"].startswith("lesson-") and not rule.get("required"):
            # Recover the owner's wording from sanctioned v0.3 teaching spans.
            spans = backend.lesson_spans(self._engine, rule["family"], version)
            return spans["condition"]["quote"], spans.get("exception", {}).get("quote", "")
        when = _predicate(rule["when"]) or "本项目的需求初审"
        if rule.get("required"):
            when += "。先核实 " + "、".join(rule["required"])
        return when, _predicate(rule["unless"])

    def _in_scope(self, rule: dict, managed_project: str | None) -> bool:
        if rule["project"] != self.project or rule["kind"] != "procedure":
            return False
        if managed_project is not None:
            return managed_project == self.project and rule["task"] == _TASK
        return rule["task"] == "review" and rule["phase"] == "before"

    def _catalog(self, guest, *, family=None, include_paused=False):
        now = self.now()
        if guest is not None:
            for row, _ in self._grants(guest, now):
                key = _digest("guest", self.owner, guest, row["digest"])[:24]
                yield (
                    row["family"],
                    Card(key, row["condition"], row["exception"], row["summary"], row["question"]),
                )
            return

        published = {row["family"]: (row, acl) for row, acl in self._grants(None, now)}
        for row in backend.revisions(
            self.db, self.project, now, family=family, include_paused=include_paused
        ):
            rule = json.loads(row["rule"])
            if not self._in_scope(rule, row["managed_project"]):
                continue
            name, version = row["family"], row["version"]
            grant, readers = published.get(name, (None, ()))
            key = _digest(
                "owner",
                self.owner,
                self.project,
                name,
                version,
                row["paused"],
                row["rule"],
                grant["digest"] if grant else None,
            )[:24]
            yield (
                name,
                Card(
                    key,
                    *self._conditions(rule, version),
                    text=rule["instruction"],
                    why=rule["why"],
                    family=name,
                    version=version,
                    paused=bool(row["paused"]),
                    corrections=row["corrections"],
                    audience=readers,
                    expires=grant["expires"] if grant else 0,
                    question=grant["question"] if grant else "",
                public_text=grant["summary"] if grant else "",
                    imported=row["managed_project"] is None,
                ),
            )

    def cards(self, *, guest: str | None = None, include_paused: bool = False) -> tuple[Card, ...]:
        """Return the complete current scope. Never silently drop a constraint."""
        if type(include_paused) is not bool or (guest is not None and include_paused):
            raise PermissionError("Only the owner may review paused lessons")
        with self.atomic(write=False):
            return tuple(card for _, card in self._catalog(guest, include_paused=include_paused))

    def lookup(self, family: str) -> Card:
        """Owner view, including a paused current lesson."""
        _identity(family)
        with self.atomic(write=False):
            for _, card in self._catalog(None, family=family, include_paused=True):
                return card
            raise MemoryConflict("No current lesson in this project")

    def _managed(self, family: str, version: int | None = None) -> Card:
        card = self.lookup(family)
        if card.imported:
            raise PermissionError("Manage imported lessons in their original engine")
        if version is not None and (type(version) is not int or card.version != version):
            raise MemoryConflict("The reviewed lesson version changed")
        return card

    def validate(
        self, keys: Sequence[str], *, guest: str | None = None, expected_generation: int
    ) -> tuple[Card, ...]:
        """Re-render approved material. Does not attest to user-supplied facts."""
        if not isinstance(keys, (tuple, list)) or not all(isinstance(key, str) for key in keys):
            raise ValueError("Expected card keys")
        if len(set(keys)) != len(keys):
            raise ValueError("Duplicate card keys")
        with self.atomic(write=False):
            self._expect(expected_generation)
            catalog = {card.key: (family, card) for family, card in self._catalog(guest)}
            result = []
            for key in keys:
                if key not in catalog:
                    raise MemoryConflict("Card no longer available")
                name, card = catalog[key]
                if guest is not None:
                    scope = {"purpose": _PURPOSE, "project": self.project}
                    context = {"card": name}
                    draft = self._engine.advise(guest, _TASK, context, **scope)
                    ready = self._engine.deliver(guest, _TASK, context, draft, **scope)
                    if ready["action"] != "advance" or [
                        advice["text"] for advice in ready["advice"]
                    ] != [card.text]:
                        raise MemoryConflict("Memory Engine withheld delivery")
                result.append(card)
            return tuple(result)

    def search(self, query: str, limit: int = 8) -> list[dict]:
        """Owner-only history. A historical hit is never an active rule."""
        _check(query, 512)
        return self._engine.search(
            query,
            project=self.project,
            limit=limit,
            # v0.3 bounds lexical expansion to 64 clauses. Longer searches
            # match the supplied wording intact, without dropping negations.
            mode="related" if len(_normalized(query)) <= 64 else "phrase",
            kinds=("decision", "feedback", "message", "quote"),
        )

    def history(self, family: str) -> list[dict]:
        """Owner audit trail. Do not export revisions with changed sources."""
        _identity(family)
        with self.atomic(write=False):
            result = []
            corrections = [
                case["version"]
                for case in self._engine.cases(family)
                if case["category"] == "correction"
            ]
            receipts = {
                item["event"]: item["version"]
                for item in self.db.execute(
                    "SELECT event,version FROM twin_memory_receipts WHERE family=? AND project=?",
                    (family, self.project),
                )
            }
            for row in self._engine.history(family):
                if row["status"] not in ("active", "retired"):
                    continue
                rule = json.loads(row["rule"])
                imported = row["version"] not in receipts.values()
                if not self._in_scope(rule, None if imported else self.project):
                    continue
                sources = []
                for event, rev in json.loads(row["evidence"]).items():
                    src = self._engine.event(event)
                    if not src or src["rev"] != rev or src["project"] != self.project:
                        break
                    sources.append({
                        "event": event,
                        "rev": rev,
                        "session": src["session"],
                        "raw": src["body"],
                        "occurred": src["occurred"],
                    })
                else:
                    when, unless = self._conditions(rule, row["version"])
                    sources.sort(key=lambda s: (receipts.get(s["event"], 0), s["occurred"]))
                    result.append({
                        "imported": imported,
                        "family": family,
                        "version": row["version"],
                        "status": row["status"],
                        "paused": row["paused"],
                        "when": when,
                        "unless": unless,
                        "text": rule["instruction"],
                        "why": rule["why"],
                        "source": sources,
                        "corrections": sum(v <= row["version"] for v in corrections),
                        "recorded": row["recorded"],
                    })
            return result

    def teach(
        self,
        *,
        event: str,
        session: str,
        raw: str,
        when: str,
        text: str,
        why: str,
        unless: str = "",
        audience: tuple[str, ...] = (),
        expected_generation: int,
    ) -> Card:
        """Call only after explicit owner confirmation of the exact lesson."""
        _identity(event)
        family = "tw-" + _digest(self.owner, self.project, event)[:20]
        return self._record(
            family, 0, event, session, raw, when, unless, text, why, audience, expected_generation
        )

    def correct(
        self,
        family: str,
        version: int,
        incident: str,
        *,
        session: str,
        raw: str,
        when: str,
        text: str,
        why: str,
        unless: str = "",
        audience: tuple[str, ...] = (),
        expected_generation: int,
    ) -> Card:
        """One incident per business error, regardless of message retries."""
        _identity(incident)
        if type(version) is not int or version < 1:
            raise ValueError("Expected a positive lesson version")
        event = "tw-fix-" + _digest(self.project, family, incident)[:32]
        return self._record(
            family,
            version,
            event,
            session,
            raw,
            when,
            unless,
            text,
            why,
            audience,
            expected_generation,
        )

    def _record(
        self,
        family,
        previous,
        event,
        session,
        raw,
        when,
        unless,
        text,
        why,
        audience,
        expected_generation,
    ) -> Card:
        _identity(session)
        _check(when)
        if unless != "":
            _check(unless)
        _check(raw, 100_000)
        _check(text, 2000)
        _check(why, 4000)
        readers = _audience(audience, self.owner)
        digest = _digest(family, previous, session, raw, when, unless, text, why, readers)
        # Engine predicates govern whether the requested card is available for
        # rendering. The owner-authored condition and exception travel together.
        rule = self._package.Rule(
            family=family,
            project=self.project,
            task=_TASK,
            when={"card": family},
            action="advance",
            instruction=text,
            why=why,
            origin=json.dumps([when, unless], ensure_ascii=False),
        )
        with self.atomic():
            receipt = self._engine.one("SELECT * FROM twin_memory_receipts WHERE event=?", event)
            if receipt:
                if receipt["project"] != self.project or receipt["digest"] != digest:
                    raise MemoryConflict("This event already has a different interpretation")
                return self._managed(family, receipt["version"])
            self._expect(expected_generation)
            if self._engine.event(event):
                raise MemoryConflict("This source is already in use")
            if previous:
                old = self._managed(family, previous)
                if old.paused:
                    raise MemoryConflict(
                        "Review the paused lesson before making another correction"
                    )
            if not self._engine.observe(
                event,
                session,
                self.owner,
                raw,
                project=self.project,
                kind="feedback",
                audience=readers,
            ):
                raise MemoryConflict("Source was withdrawn or superseded")
            if previous:
                prior = self._engine.history(family)[-1]
                refs = {**json.loads(prior["evidence"]), event: 1}
                version = self._engine.correct(
                    family, previous, event, rule, refs, _test(self.project, family)
                )
            else:
                version = self._engine.learn(
                    event,
                    rule=rule,
                    expected_generation=self.generation,
                    tests={
                        "requested": _test(self.project, family),
                        "other": _test(self.project, family, positive=False),
                    },
                )
            self.db.execute(
                "INSERT INTO twin_memory_receipts VALUES(?,?,?,?,?)",
                (event, self.project, family, version, digest),
            )
            return self.lookup(family)

    def pause(self, family: str, version: int, *, expected_generation: int) -> Card:
        with self.atomic():
            self._expect(expected_generation)
            self._managed(family, version)
            self._engine.pause(family, version, expected_generation=expected_generation)
            return self.lookup(family)

    def restore(self, family: str, version: int, *, example: str, expected_generation: int) -> Card:
        """Only the owner can attest to an independent successful replay."""
        _check(example, 4000)
        with self.atomic():
            self._expect(expected_generation)
            lesson = self._managed(family, version)
            if not lesson.paused:
                raise MemoryConflict("Lesson is not paused")
            normalized = _normalized(example)
            if any(
                _normalized(source["raw"]) == normalized
                for source in self.history(family)[-1]["source"]
            ):
                raise MemoryConflict("Use a fresh positive example")
            token = _digest(normalized)
            if any(c["case_id"] == "review-" + token for c in self._engine.cases(family)):
                raise MemoryConflict("Use a fresh positive example")
            test = _test(self.project, family, example=token)
            self._engine.restore(family, version, {"review-" + token: test})
            return self.lookup(family)

    def check_audience(self, family: str, version: int, readers: Sequence[str]) -> None:
        """Preflight for the human preview. Publish rechecks inside its own transaction."""
        required = set(_audience(readers, self.owner))
        with self.atomic(write=False):
            self._managed(family, version)
            revision = self._engine.history(family)[-1]
            # Only manually taught Twin receipts. Existing grants cannot be widened.
            sources = self._engine._all_sources(json.loads(revision["evidence"]))
            if not sources or any(not required <= self._engine._allowed(source) for source in sources):
                raise AudienceDenied("Outside the maximum audience of one or more sources")

    def publish(
        self,
        family: str,
        version: int,
        *,
        summary: str,
        question: str,
        audience: tuple[str, ...],
        expires: int,
        expected_generation: int,
    ) -> Card:
        """Separate approval covers condition, exception, summary and question."""
        _check(summary)
        if question != "":
            _check(question)
        readers = _audience(audience, self.owner)
        if not readers or type(expires) is not int or not 0 < expires < 2**63:
            raise ValueError("Publication requires readers and a valid expiry")
        with self.atomic():
            self._expect(expected_generation)
            card = self._managed(family, version)
            if card.paused or expires <= self.now():
                raise MemoryConflict("Cannot publish a paused or expired lesson")
            for guest in readers:
                member = self._engine.one("SELECT enabled FROM members WHERE id=?", guest)
                if member is None:
                    self._engine.member(guest)
                elif not member["enabled"]:
                    raise PermissionError("Member disabled")
            try:
                self._engine.publish(
                    family,
                    version,
                    summary=summary,
                    question=question or None,
                    audience=list(readers),
                    expires=expires,
                    project=self.project,
                    purpose=_PURPOSE,
                    expected_generation=self.generation,
                )
            except PermissionError as exc:
                raise AudienceDenied("A source excludes the requested audience") from exc
            stamp = _digest(
                self.project,
                family,
                version,
                readers,
                expires,
                card.when,
                card.unless,
                summary,
                question,
            )
            self.db.execute(
                "INSERT INTO twin_memory_grants VALUES(?,?,?,?,?)",
                (family, version, card.when, card.unless, f"{self.generation}.{stamp}"),
            )
            return self.lookup(family)

    def revoke(self, family: str, *, expected_generation: int) -> None:
        with self.atomic():
            self._expect(expected_generation)
            self._managed(family)
            self._engine.revoke(family)

    def forget(self, family: str, *, expected_generation: int) -> None:
        with self.atomic():
            self._expect(expected_generation)
            receipts = self.db.execute(
                "SELECT event FROM twin_memory_receipts WHERE family=? AND project=?",
                (family, self.project),
            ).fetchall()
            if not receipts:
                raise MemoryConflict("No managed lesson in this project")
            for row in receipts:
                current = self._engine.event(row["event"])
                if current and (current["project"] != self.project or current["rev"] != 1):
                    raise MemoryConflict("Source has been replaced outside this profile")
                self._engine.forget(row["event"])
            self.db.execute(
                "DELETE FROM twin_memory_receipts WHERE family=? AND project=?",
                (family, self.project),
            )
