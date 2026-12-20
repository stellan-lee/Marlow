"""Owner-only pilot measurements. The caller owns the transaction and case ACL.

Subjects are stable work items or independent evaluations, never messages.
Facts append to the original cohort. Operational activity uses the local day
on which it happened. No message, channel or model output belongs here.
"""
from __future__ import annotations

import hashlib
import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timedelta
from datetime import time as local_time
from itertools import groupby
from operator import itemgetter
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_WEEK = 7 * 86400
_OUTCOMES = {
    "adopted": "独立推进",
    "handoff": "已转交本人",
    "rework": "错误返工",
    "stuck": "仍卡住",
    "unanswered": "无反馈",
}
_AUDITS = {"transfer": "迁移通过", "resume": "续办通过", "recurrence": "同类再犯"}
_COUNTERS = ("teaching", "background", "correction", "incident")
_TIMERS = ("teaching_time", "handling_time", "audit_time", "rework_time")


def _key(value: str) -> bytes:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing metric key")
    return hashlib.sha256(value.encode("utf-8")).digest()


def _union(windows: list[tuple[int, int]]) -> int | None:
    """Sum the union of half-open intervals. An unobserved duration is unknown."""
    if not windows:
        return None
    total = 0
    end = min(windows)[0]
    for start, stop in sorted(windows):
        total += max(0, stop - max(start, end))
        end = max(end, stop)
    return total


def _rate(n: int, d: int) -> str:
    return f"{n}/{d}（{n / d:.1%}）" if d else "暂无样本"


class Metrics:
    def __init__(self, db: sqlite3.Connection, *, timezone: str = "UTC",
                 clock: Callable[[], float] = time.time):
        self.db, self.clock = db, clock
        try:
            self.zone = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, TypeError) as exc:
            raise ValueError("invalid metrics timezone") from exc
        # The owner database already has a schema. Never use executescript
        # here: it commits a pending transaction, including unrelated work.
        db.execute("""CREATE TABLE IF NOT EXISTS metrics_subjects(
            scope TEXT NOT NULL, subject BLOB NOT NULL, opened INTEGER NOT NULL,
            PRIMARY KEY(scope, subject)) WITHOUT ROWID""")
        db.execute("""CREATE TABLE IF NOT EXISTS metrics_events(
            seq INTEGER PRIMARY KEY, scope TEXT NOT NULL, event BLOB NOT NULL,
            subject BLOB, at INTEGER NOT NULL, value TEXT NOT NULL, seconds INTEGER,
            UNIQUE(scope, event),
            FOREIGN KEY(scope, subject) REFERENCES metrics_subjects(scope, subject))""")
        db.execute("CREATE INDEX IF NOT EXISTS metrics_cohort ON metrics_subjects(opened)")
        db.execute("CREATE INDEX IF NOT EXISTS metrics_history ON metrics_events(scope, subject, at)")
        db.execute("CREATE INDEX IF NOT EXISTS metrics_activity ON metrics_events(at) WHERE subject IS NULL")

    def _at(self, at: int | None) -> int:
        ts = int(self.clock()) if at is None else at
        if type(ts) is not int or ts < 0:
            raise ValueError("expected Unix seconds")
        try:
            datetime.fromtimestamp(ts, self.zone)
        except (ValueError, OverflowError, OSError) as exc:
            raise ValueError("expected Unix seconds") from exc
        return ts

    def open(self, case: str, *, at: int | None = None) -> None:
        """Register an eligible request at intake, including model failures."""
        self.db.execute(
            "INSERT OR IGNORE INTO metrics_subjects VALUES ('case', ?, ?)",
            (_key(case), self._at(at)),
        )

    def _append(self, scope: str, subject: bytes | None, value: str, event: str,
                at: int | None, seconds: int | None = None) -> None:
        key, ts = _key(event), self._at(at)
        previous = self.db.execute(
            "SELECT subject, value, seconds FROM metrics_events WHERE scope=? AND event=?",
            (scope, key),
        ).fetchone()
        if previous is not None:
            if tuple(previous) != (subject, value, seconds):
                raise ValueError("metric event reused with different data")
            return  # Delayed retries retain the time of the first write.
        if subject is not None:
            if scope in _AUDITS:
                self.db.execute("INSERT OR IGNORE INTO metrics_subjects VALUES (?, ?, ?)",
                                (scope, subject, ts))
            if not self.db.execute(
                "SELECT 1 FROM metrics_subjects WHERE scope=? AND subject=? AND opened<=?",
                (scope, subject, ts),
            ).fetchone():
                raise ValueError("unknown or not yet opened metric subject")
        self.db.execute(
            "INSERT INTO metrics_events(scope, event, subject, at, value, seconds) "
            "VALUES (?, ?, ?, ?, ?, ?)", (scope, key, subject, ts, value, seconds),
        )

    def feedback(self, case: str, outcome: str, *, event: str, at: int | None = None) -> None:
        if outcome not in ("adopted", "stuck", "handoff", "rework", "audited"):
            raise ValueError("invalid case feedback")
        self._append("case", _key(case), outcome, event, at)

    def audit(self, dimension: str, sample: str, verdict: str, *, event: str,
              at: int | None = None) -> None:
        """One owner decision per independent sample. A new event revises it."""
        if dimension not in _AUDITS or not (
            verdict in ("pass", "fail", "pending")
            or (dimension == "resume" and verdict == "ambiguous")
        ):
            raise ValueError("invalid owner audit")
        self._append(dimension, _key(sample), verdict, event, at)

    def record(self, kind: str, *, event: str, at: int | None = None,
               seconds: int | None = None) -> None:
        """Register a counted activity or a measured interval ending at 'at'."""
        if kind not in (*_COUNTERS, *_TIMERS):
            raise ValueError("unknown metric")
        if seconds is not None and (
            kind not in ("teaching", *_TIMERS) or type(seconds) is not int
            or not 0 <= seconds <= 86400
        ):
            raise ValueError("invalid measured duration")
        if kind in _TIMERS and seconds is None:
            raise ValueError("missing measured duration")
        self._append("activity:" + kind, None, kind, event, at, seconds)

    def _boundary(self, day: date) -> int:
        return int(datetime.combine(day, local_time.min, self.zone).timestamp())

    def _activity(self, start: int, end: int, now: int) -> dict:
        counts = dict.fromkeys(_COUNTERS, 0)
        spans = {kind: [] for kind in _TIMERS}
        # A recorded interval can cross midnight. Include the following day
        # for closed cohorts, then clip it to the requested local period.
        for at, value, seconds in self.db.execute(
            "SELECT at,value,seconds FROM metrics_events "
            "WHERE subject IS NULL AND at BETWEEN ? AND ?", (start, min(end + 86400, now)),
        ):
            if value in counts and at < end:
                counts[value] += 1
            if seconds is not None:
                lo, hi = max(start, at - seconds), min(end, at)
                if hi > lo or (seconds == 0 and at < end):
                    spans["teaching_time" if value == "teaching" else value].append((lo, hi))
        timers = {kind: _union(windows) for kind, windows in spans.items()}
        return {**counts, **timers, "total_seconds": _union(sum(spans.values(), []))}

    def daily(self, *, now: int | None = None) -> dict:
        ts = self._at(now)
        day = datetime.fromtimestamp(ts, self.zone).date()
        r = self._activity(self._boundary(day), self._boundary(day + timedelta(days=1)), ts)
        return {"questions": r["teaching"], "seconds": r["teaching_time"] or 0,
                "background": r["background"]}

    def weekly(self, *, weeks_ago: int = 1, now: int | None = None,
               baseline_seconds: int | None = None) -> dict:
        """Local Monday cohort as of now. Settlement requires 168 elapsed hours."""
        if baseline_seconds is not None and (
            type(baseline_seconds) is not int or baseline_seconds < 0
        ):
            raise ValueError("expected a comparable baseline in seconds")
        if type(weeks_ago) is not int or weeks_ago < 0:
            raise ValueError("invalid week")
        ts = self._at(now)
        day = datetime.fromtimestamp(ts, self.zone).date()
        try:
            first = day - timedelta(days=day.weekday(), weeks=weeks_ago)
            last = first + timedelta(days=6)
            start, end = self._boundary(first), self._boundary(last + timedelta(days=1))
        except OverflowError as exc:
            raise ValueError("invalid week") from exc
        rows = self.db.execute(
            """SELECT s.scope, s.subject, s.opened, e.at, e.value
               FROM metrics_subjects s LEFT JOIN metrics_events e
                ON e.scope=s.scope AND e.subject=s.subject AND e.at<=?
               WHERE s.opened>=? AND s.opened<? AND s.opened<=?
               ORDER BY s.opened,s.scope,s.subject,e.at,e.seq""",
            (ts, start, end, ts),
        )
        outcomes = dict.fromkeys(_OUTCOMES, 0)
        audits = {dim: dict.fromkeys(("pass", "fail", "ambiguous", "pending"), 0)
                  for dim in _AUDITS}
        pending = audited = 0
        revisions = Counter()
        for (scope, _, opened), events in groupby(rows, itemgetter(0, 1, 2)):
            if scope != "case":
                verdict = "pending"
                for row in events:
                    verdict = row[4]
                audits[scope][verdict] += 1
                continue
            due = opened + _WEEK
            if due > ts:
                pending += 1
                continue
            outcome = settled = "unanswered"
            checked = False
            for _, _, _, when, value in events:
                if value == "audited":
                    checked = True
                elif value is not None:
                    # Rework and owner intervention cannot be erased by a
                    # later approval. A reopening can supersede adoption.
                    if value == "rework" or outcome not in ("rework", "handoff"):
                        outcome = value
                    if when <= due:
                        settled = outcome
            outcomes[outcome] += 1
            audited += int(checked)
            if settled != outcome:
                revisions[outcome] += 1
        mature = sum(outcomes.values())
        activity = self._activity(start, end, ts)
        # Supplying a matched baseline is an explicit operator assertion.
        # Never extrapolate savings from partial or unobserved time.
        net = None
        if (baseline_seconds is not None and mature and not pending
                and all(activity[k] is not None for k in _TIMERS)):
            net = baseline_seconds - activity["total_seconds"]
        return {
            "start": first.isoformat(), "end": last.isoformat(), "timezone": self.zone.key,
            "as_of": ts, "mature": mature, "pending": pending, "total": mature + pending,
            "outcomes": outcomes, "audited": audited, "feedback": mature - outcomes["unanswered"],
            "revisions": dict(revisions), "audits": audits,
            "activity": activity, "net_seconds": net, "baseline_seconds": baseline_seconds,
        }

    def render(self, *, weeks_ago: int = 1, now: int | None = None,
               baseline_seconds: int | None = None) -> str:
        r = self.weekly(weeks_ago=weeks_ago, now=now, baseline_seconds=baseline_seconds)
        n, o, a = r["mature"], r["outcomes"], r["activity"]
        lines = [
            f"初审周报 · {r['start']} 至 {r['end']}（{r['timezone']}）",
            f"受理 {r['total']} 件 · 已满 7 天 {n} 件 · 未到期 {r['pending']} 件",
            f"独立推进 {_rate(o['adopted'], n)}",
            " · ".join(f"{label} {o[key]}" for key, label in _OUTCOMES.items() if key != "adopted"),
            f"结果反馈 {_rate(r['feedback'], n)} · 本人抽查 {_rate(r['audited'], n)}",
        ]
        if r["revisions"]:
            lines.append("到期后修订为 " + " · ".join(
                f"{_OUTCOMES[key]} {count}" for key, count in r["revisions"].items()
            ))
        for dim, label in _AUDITS.items():
            marks = r["audits"][dim]
            score = marks["fail" if dim == "recurrence" else "pass"]
            note = f" · 待评 {marks['pending']}"
            if dim == "resume":
                note += f" · 指代不明 {marks['ambiguous']}"
            lines.append(f"{label} {_rate(score, marks['pass'] + marks['fail'])}{note}")
        elapsed = a["teaching_time"]
        duration = "未计时" if elapsed is None else f"已记录 {elapsed} 秒"
        lines.extend([
            f"当周教学 {a['teaching']} 题 · 背景不足 {a['background']} 题 · {duration}",
            f"已登记纠正 {a['correction']} 次 · 越权事件记录 {a['incident']} 件",
        ])
        total, net = a["total_seconds"], r["net_seconds"]
        actual = "未计时" if total is None else f"已记录 {total} 秒"
        savings = "暂无可比样本" if net is None else f"{net} 秒"
        lines.append(f"本人用时 {actual} · 净节省 {savings}")
        return "\n".join(lines)
