"""Replay owner decisions and colleague feedback in a dedicated profile DB."""
import sqlite3
from datetime import datetime

import pytest

from marlow_twin.metrics import Metrics


def epoch(timestamp):
    return int(datetime.fromisoformat(timestamp).timestamp())


MON = epoch("2026-12-07T00:00:00+07:00")
DAY = 86400
ZONE = "Asia/Bangkok"


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("BEGIN IMMEDIATE")
    yield conn
    conn.close()


@pytest.fixture
def m(db):
    return Metrics(db, timezone=ZONE, clock=lambda: MON)


def test_enclosing_transaction_includes_schema_and_business_writes(db):
    db.execute("CREATE TABLE existing_secret(k TEXT)")
    db.execute("INSERT INTO existing_secret VALUES('unrelated')")
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    db.execute("DELETE FROM existing_secret")
    m = Metrics(db)
    m.open("case")
    m.feedback("case", "adopted", event="reply")
    m.record("incident", event="investigation")
    assert db.in_transaction
    db.rollback()
    assert db.execute("SELECT k FROM existing_secret").fetchone()[0] == "unrelated"
    assert not db.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'metrics_%'").fetchone()


def test_no_real_names_content_or_keys_persist_after_restart(db, m):
    m.open("Case Alice 需保密")
    m.feedback("Case Alice 需保密", "handoff", event="sensitive reply@channel")
    m.record("correction", event="敏感编号")
    m.audit("transfer", "original prompt", "pass", event="sensitive reply@channel")
    db.commit()
    dump = "\n".join(db.iterdump())
    for text in ("Alice", "需保密", "sensitive", "敏感编号", "original prompt"):
        assert text not in dump
    db.execute("BEGIN IMMEDIATE")
    m = Metrics(db, timezone=ZONE, clock=lambda: MON + 7 * DAY)
    assert m.weekly()["outcomes"]["handoff"] == 1


def test_week_with_no_mature_cases_has_no_rates(m):
    m.open("one")
    m.feedback("one", "adopted", event="reply")
    m.open("another", at=MON + DAY)
    r = m.weekly(weeks_ago=0)
    assert r["start"] == "2026-12-07"
    assert r["end"] == "2026-12-13"
    assert r["mature"] == 0 and r["pending"] == r["total"] == 1
    report = m.render(weeks_ago=0)
    assert "独立推进 暂无样本" in report and "未计时" in report
    assert "%" not in report
    assert m.weekly(weeks_ago=0, now=MON + 7 * DAY - 1)["mature"] == 0
    r = m.weekly(now=MON + 7 * DAY)
    assert r["mature"] == r["pending"] == r["feedback"] == 1


def test_real_denominator_is_intake_with_no_reward_for_repeat_feedback(m):
    for case in range(20):
        m.open(str(case))
        m.open(str(case), at=MON + DAY)
    for case in range(16):
        m.feedback(str(case), "adopted", event=str(case))
        m.feedback(str(case), "adopted", event=str(case), at=MON + DAY)
    for case in range(12, 16):
        m.feedback(str(case), "handoff", event=f"h{case}")
    m.feedback("12", "rework", event="rw")
    m.feedback("12", "adopted", event="later")
    m.feedback("13", "adopted", event="reluctant")
    for case in ("16", "17"):
        m.feedback(case, "stuck", event=f"s{case}")
    for case in ("2", "19"):
        m.feedback(case, "audited", event=f"a{case}")
        m.feedback(case, "audited", event=f"b{case}")
    r = m.weekly(now=MON + 10 * DAY)
    assert r["total"] == r["mature"] == 20 and r["pending"] == 0
    assert r["outcomes"] == {"adopted": 12, "handoff": 3, "rework": 1,
                             "stuck": 2, "unanswered": 2}
    assert r["feedback"] == 18 and r["audited"] == 2
    report = m.render(now=MON + 10 * DAY)
    assert "独立推进 12/20（60.0%）" in report
    assert "结果反馈 18/20（90.0%）" in report
    assert "本人抽查 2/20（10.0%）" in report


def test_late_revision_affects_original_week_and_history_remains_readable(m):
    m.open("one")
    m.feedback("one", "adopted", event="first")
    m.feedback("one", "stuck", event="second", at=MON + 8 * DAY)
    m.feedback("one", "rework", event="third", at=MON + 9 * DAY)
    assert m.weekly(now=MON + 7 * DAY)["outcomes"]["adopted"] == 1
    assert m.weekly(now=MON + 8 * DAY)["outcomes"]["stuck"] == 1
    changed = m.weekly(now=MON + 9 * DAY)
    assert changed["outcomes"]["rework"] == 1
    assert changed["revisions"] == {"rework": 1}
    assert "到期后修订为 错误返工 1" in m.render(now=MON + 10 * DAY)
    assert m.weekly(weeks_ago=0, now=MON + 9 * DAY)["total"] == 0


def test_local_weeks_and_elapsed_168h_cross_dst(db):
    # 2026 spring-forward Sunday in New York makes this calendar week 167h.
    start = epoch("2026-03-02T00:00:00-05:00")
    end = epoch("2026-03-09T00:00:00-04:00")
    m = Metrics(db, timezone="America/New_York", clock=lambda: start)
    m.open("old", at=start - 1)
    m.open("on boundary")
    m.open("next week", at=end)
    r = m.weekly(now=end)
    assert r["start"] == "2026-03-02" and r["total"] == r["pending"] == 1
    assert m.weekly(now=end + 3600)["mature"] == 1
    assert m.weekly(weeks_ago=0, now=end)["total"] == 1


def test_human_samples_are_unique_in_original_week_and_pending_is_explicit(m):
    m.audit("transfer", "A", "pending", event="preregister")
    m.audit("transfer", "B", "pending", event="unjudged")
    m.audit("transfer", "A", "fail", event="revision", at=MON + DAY)
    m.audit("transfer", "A", "pass", event="review", at=MON + 7 * DAY)
    m.audit("resume", "A", "pass", event="review")
    m.audit("resume", "B", "ambiguous", event="another")
    m.audit("recurrence", "A", "pass", event="A")
    m.audit("recurrence", "B", "fail", event="B")
    assert m.weekly(weeks_ago=0, now=MON + DAY)["audits"]["transfer"]["fail"] == 1
    report = m.render(now=MON + 8 * DAY)
    assert "迁移通过 1/1（100.0%） · 待评 1" in report
    assert "续办通过 1/1（100.0%） · 待评 0 · 指代不明 1" in report
    assert "同类再犯 1/2（50.0%）" in report
    assert m.weekly(weeks_ago=0, now=MON + 8 * DAY)["audits"]["transfer"]["pass"] == 0


def test_activities_deduplicate_across_channels_without_invented_time(m):
    m.record("teaching", event="card")
    m.record("teaching", event="card", at=MON + 60)
    m.record("background", event="card")
    m.record("correction", event="incident")
    m.record("incident", event="incident")
    now = MON + 1200
    assert m.weekly(weeks_ago=0, now=now)["activity"]["total_seconds"] is None
    m.record("teaching_time", event="card", at=MON + 300, seconds=200)
    m.record("teaching", event="other", at=MON + 600, seconds=400)
    m.record("handling_time", event="work", at=MON + 200, seconds=200)
    m.record("audit_time", event="check", at=MON + 500, seconds=250)
    m.record("rework_time", event="fix", at=MON + 1000, seconds=200)
    assert m.daily(now=now) == {"questions": 2, "background": 1, "seconds": 500}
    a = m.weekly(weeks_ago=0, now=now)["activity"]
    assert a["total_seconds"] == 800 and a["correction"] == a["incident"] == 1
    assert "已记录 500 秒" in m.render(weeks_ago=0, now=now)


def test_activity_across_local_week_and_hourly_gaps(m):
    m.record("teaching_time", at=MON + 10, event="first", seconds=20)
    m.record("teaching_time", at=MON + 20, event="second", seconds=10)
    assert m.daily(now=MON + 5)["seconds"] == 0
    assert m.daily(now=MON + 20)["seconds"] == 20
    assert m.weekly(now=MON + 20)["activity"]["teaching_time"] == 10


def test_replay_with_different_data_and_invalid_arguments_do_not_corrupt(m):
    m.open("one")
    m.open("two")
    m.feedback("one", "adopted", event="a")
    m.audit("transfer", "one", "fail", event="a")
    for call in (
        lambda: m.open(" "),
        lambda: m.feedback("two", "adopted", event="a"),
        lambda: m.feedback("one", "rework", event="a"),
        lambda: m.feedback("unknown", "stuck", event="b"),
        lambda: m.feedback("one", "stuck", event="b", at=MON - 1),
        lambda: m.feedback("one", "unknown", event="b"),
        lambda: m.record("unknown", event="c"),
        lambda: m.record("correction", event="d", seconds=3),
        lambda: m.record("teaching_time", event="e"),
        lambda: m.record("teaching_time", event="f", seconds=-1),
        lambda: m.record("teaching_time", event="g", seconds=True),
        lambda: m.record("teaching_time", event="h", seconds=86401),
        lambda: m.audit("transfer", "two", "pass", event="a"),
        lambda: m.audit("transfer", "two", "ambiguous", event="b"),
        lambda: m.audit("other", "two", "fail", event="a"),
        lambda: m.daily(now=True),
        lambda: m.weekly(weeks_ago=-1),
        lambda: m.weekly(weeks_ago=10**80),
    ):
        with pytest.raises(ValueError):
            call()
    r = m.weekly(now=MON + 7 * DAY)
    assert r["total"] == 2 and r["outcomes"]["adopted"] == 1
    assert sum(r["audits"]["transfer"].values()) == 1


def test_net_savings_require_complete_reporting_and_can_be_negative(m):
    m.open("event")
    m.record("handling_time", event="work", at=MON + 2400, seconds=2400)
    m.record("audit_time", event="check", at=MON + 3000, seconds=600)
    m.record("teaching_time", event="session", at=MON + 3900, seconds=900)
    ts = MON + 7 * DAY
    assert m.weekly(now=ts, baseline_seconds=7200)["net_seconds"] is None
    m.record("rework_time", event="fix", at=MON + 4500, seconds=600)
    assert m.weekly(now=ts, baseline_seconds=7200)["net_seconds"] == 2700
    assert m.weekly(now=ts, baseline_seconds=3600)["net_seconds"] == -900
    assert m.weekly(now=ts)["net_seconds"] is None
    assert "本人用时 已记录 4500 秒 · 净节省 -900 秒" in m.render(now=ts, baseline_seconds=3600)
    m.open("later", at=MON + DAY)
    assert m.weekly(now=ts, baseline_seconds=7200)["net_seconds"] is None


def test_metrics_share_atomic_boundary_with_real_engine_when_installed(tmp_path):
    pytest.importorskip("marlow_memory")
    from marlow_twin.memory import Memory

    path = tmp_path / "memory.sqlite3"
    with Memory(path, "owner", "pilot", clock=lambda: MON) as mem:
        before = mem.generation
        with mem.atomic():
            m = Metrics(mem.db, clock=mem.now, timezone=ZONE)
            m.open("case")
        with pytest.raises(RuntimeError, match="interrupted"):
            with mem.atomic():
                m.feedback("case", "adopted", event="example")
                raise RuntimeError("interrupted")
        assert mem.generation == before

    with Memory(path, "owner", "pilot", clock=lambda: MON + 7 * DAY) as mem, mem.atomic():
        r = Metrics(mem.db, clock=mem.now, timezone=ZONE).weekly()
        assert r["mature"] == r["outcomes"]["unanswered"] == 1
        assert mem.generation == before
