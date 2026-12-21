"""No gateway, user profile, remote APIs or timers are required for these tests."""

from datetime import datetime, timedelta, timezone
import json
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gateway import personal_followups as pf


def schedule(at="00:00", every=1440):
    return {"at": at, "every_minutes": every}


DAY = datetime(2026, 12, 22, tzinfo=timezone(timedelta(hours=8)))


@pytest.mark.parametrize(
    "at,period",
    [
        ("00:60", 60),
        ("24:00", 60),
        ("12:00", 0),
        ("00:00", True),
        ("2:00", 60),
        ("00:00", 1),
        ("00:00", 61),
        ("00:00", 2880),
    ],
)
def test_invalid_schedule(at, period):
    with pytest.raises(ValueError):
        pf._latest_slot(DAY, schedule(at, period))


def test_offsets_wakeup_and_missing_initial_receipt(tmp_path):
    path = tmp_path / "state.json"
    plan = dict(sync=schedule("00:15", 60), organize=schedule("03:30"))
    assert not pf._pending(path, DAY, plan)[1]
    path.write_text(json.dumps({"sync": (DAY - timedelta(hours=5)).isoformat()}))
    assert pf._pending(path, DAY, plan)[1] == {"sync": DAY - timedelta(minutes=45)}
    assert pf._pending(path, DAY + timedelta(hours=10, minutes=32), plan)[1] == {
        "sync": DAY + timedelta(hours=10, minutes=15),
        "organize": DAY + timedelta(hours=3, minutes=30),
    }


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("MARLOW_HOME", str(tmp_path))
    plans = dict(
        teams=dict(sync=schedule("00:00", 60), organize=schedule()),
        feishu=dict(sync=schedule(), organize=schedule()),
    )
    prefs = dict(
        enabled=True,
        shared_knowledge=True,
        twin_enabled=True,
        feishu_enabled=True,
        okr_enabled=True,
        schedules=plans,
    )
    config = {"memory": {"personal_assistant": prefs}}
    events = {"teams": [], "feishu": []}

    def event(source, what, report):
        def record(*args, **kwargs):
            if "authorized" in kwargs:
                assert kwargs["authorized"]() is True
            events[source].append((what, kwargs))
            return report

        return record

    sync = SimpleNamespace(sync=event("teams", "sync", dict(status="ok")))
    digest = SimpleNamespace(organize=event("teams", "organize", dict(status="ok")))
    monkeypatch.setitem(sys.modules, "agent.teams_sync", sync)
    monkeypatch.setitem(sys.modules, "agent.teams_digest", digest)
    monkeypatch.setattr(pf, "sync_daily", event("feishu", "docs", dict(status="ok")))
    monkeypatch.setattr(pf, "sync_okr", event("feishu", "okr", dict(status="ok")))
    monkeypatch.setattr(
        "agent.personal_twin.refresh", event("feishu", "organize", True)
    )
    monkeypatch.setattr(pf, "read_raw_config", lambda: config)
    clock = [DAY]
    monkeypatch.setattr(pf, "now", lambda: clock[0])

    def make():
        return pf.DailyFollowups(threading.Event(), {}, None)

    def tick(worker):
        worker.tick()
        for t in [worker.worker, *worker._workers.values()]:
            if t:
                t.join(timeout=5)
                assert not t.is_alive()

    return SimpleNamespace(
        home=tmp_path,
        sync=sync,
        digest=digest,
        make=make,
        tick=tick,
        clock=clock,
        prefs=prefs,
        events=events,
        plans=plans,
        config=config,
    )


def test_midnight_and_durable_slots_with_reloaded_config(runtime):
    r = runtime
    a = r.make()
    r.tick(a)
    assert not a._retry_at
    assert [k for k, _ in r.events["feishu"]] == ["docs", "okr", "organize"]
    assert r.events["feishu"][0][1]["force"] and r.events["feishu"][1][1]["force"]
    assert [k for k, _ in r.events["teams"]] == ["sync", "organize"]
    assert r.events["teams"][1][1]["until"] == DAY
    path = r.home / "memory-workspaces/local-owner/notifications/schedule-teams.json"
    assert json.loads(path.read_text()) == {
        "sync": DAY.isoformat(),
        "organize": DAY.isoformat(),
    }
    assert path.stat().st_mode & 0o077 == 0
    r.tick(a)
    b = r.make()
    r.tick(b)
    assert b._workers == {}
    r.clock[0] += timedelta(hours=7, minutes=19)
    r.tick(b)
    assert [k for k, _ in r.events["teams"]] == ["sync", "organize", "sync"]
    assert len(r.events["feishu"]) == 3
    r.plans["teams"]["organize"] = schedule("07:15")
    r.plans["feishu"]["sync"] = schedule("00:15", 60)
    r.tick(b)
    assert r.events["teams"][-1][1]["until"] == DAY + timedelta(hours=7, minutes=15)
    assert [k for k, _ in r.events["feishu"]] == [
        "docs",
        "okr",
        "organize",
        "docs",
        "okr",
    ]


def test_partial_retries_without_organizing_or_advancing(runtime):
    r = runtime
    a = r.make()
    original = r.sync.sync
    r.sync.sync = Mock(return_value={"status": "partial"})
    r.tick(a)
    assert "teams" in a._retry_at
    assert not pf._file(r.home, "schedule-teams.json").exists()
    r.tick(a)
    assert r.sync.sync.call_count == 1 and not r.events["teams"]
    assert len(r.events["feishu"]) == 3
    r.sync.sync = original
    a._retry_at.clear()
    r.tick(a)
    assert [k for k, _ in r.events["teams"]] == ["sync", "organize"]


def test_organize_retry_does_not_repeat_sync(runtime):
    r = runtime
    a = r.make()
    original = r.digest.organize
    r.digest.organize = Mock(side_effect=RuntimeError("fake"))
    r.tick(a)
    assert json.loads(pf._file(r.home, "schedule-teams.json").read_text()) == {
        "sync": DAY.isoformat()
    }
    a._retry_at.clear()
    r.digest.organize = original
    r.tick(a)
    assert [k for k, _ in r.events["teams"]] == ["sync", "organize"]


def test_blocked_worker_and_revocation(runtime):
    r = runtime
    a = r.make()
    release = threading.Event()

    def block(*args, authorized):
        release.wait(timeout=4)
        assert not authorized()
        return {"status": "cancelled"}

    r.sync.sync = Mock(side_effect=block)
    try:
        a.tick()
        a._workers["feishu"].join(timeout=3)
        assert len(r.events["feishu"]) == 3
        a.tick()
        assert r.sync.sync.call_count == 1
        r.prefs["shared_knowledge"] = False
    finally:
        release.set()
        a._workers["teams"].join(timeout=3)
    assert not pf._file(r.home, "schedule-teams.json").exists()


@pytest.mark.parametrize(
    "gate", ["disabled", "no_sharing", "no_write", "stopped", "no_plan", "bad_plan"]
)
def test_disabled(runtime, gate):
    r = runtime
    a = r.make()
    if gate == "disabled":
        r.prefs["enabled"] = False
    if gate == "no_sharing":
        r.prefs["shared_knowledge"] = False
    if gate == "no_write":
        r.config["memory"]["memory_write_mode"] = "read-only"
    if gate == "stopped":
        a.stop.set()
    if gate == "no_plan":
        r.plans.pop("teams")
    if gate == "bad_plan":
        r.plans["teams"]["sync"] = schedule("bad")
    r.tick(a)
    assert r.events["teams"] == []


def test_feishu_disabled_does_not_disable_teams(runtime):
    runtime.prefs["feishu_enabled"] = False
    runtime.tick(runtime.make())
    assert not runtime.events["feishu"]
    assert len(runtime.events["teams"]) == 2


def test_legacy_profile(runtime):
    runtime.prefs.pop("schedules")
    runtime.prefs["sync_hour"] = 1
    a = runtime.make()
    runtime.tick(a)
    assert not runtime.events["feishu"]
    runtime.clock[0] += timedelta(hours=1)
    runtime.tick(a)
    runtime.tick(a)
    assert len(runtime.events["feishu"]) == 3 and not runtime.events["teams"]
    assert "force" not in runtime.events["feishu"][0][1]


def test_forced_okr_reread_preserves_original_baseline(tmp_path, monkeypatch):
    from agent import personal_okr as okr

    monkeypatch.setattr(okr, "_today", lambda: DAY.date())
    monkeypatch.setattr(okr, "_binding", lambda *a: ("binding", [], True))
    read = Mock(side_effect=lambda *a: dict(status="ok", team=[], links=[]))
    monkeypatch.setattr(okr, "_collect", read)
    baselines = []

    def alerts(state, previous, day):
        baselines.append(previous)
        return {}

    monkeypatch.setattr(okr, "_alerts", alerts)
    assert okr.sync_okr(tmp_path, force=True)["status"] == "ok"
    assert okr.sync_okr(tmp_path)["status"] == "skipped"
    assert okr.sync_okr(tmp_path, force=True)["status"] == "ok"
    assert read.call_count == 2
    assert baselines == [{"cycles": {}, "links": None}] * 2
    assert (
        okr.sync_okr(tmp_path, force=True, authorized=lambda: False)["status"]
        == "cancelled"
    )
    assert read.call_count == 2


@pytest.mark.parametrize("failed", ["docs", "okr"])
def test_feishu_healthy_source_retains_own_reminder(runtime, monkeypatch, failed):
    runner = runtime.make()
    monkeypatch.setattr(pf, "sync_daily" if failed == "docs" else "sync_okr",
                        lambda *a, **kw: {"status": "failed"})
    run = Mock(return_value=True)
    monkeypatch.setattr(runner, "_organize", run)
    runtime.tick(runner)
    run.assert_called_once_with("", failed != "docs", failed != "okr")
    assert "feishu" in runner._retry_at
    assert "teams" not in runner._retry_at


def test_enable_midday_without_replaying_yesterdays_digest(tmp_path):
    path=tmp_path/"receipts.json"
    path.write_text(json.dumps({"start_after": (DAY+timedelta(hours=16)).isoformat()}))
    plan=dict(sync=schedule("00:00",60),organize=schedule())
    assert pf._pending(path,DAY+timedelta(hours=17),plan)[1]=={"sync":DAY+timedelta(hours=17)}
    tomorrow=DAY+timedelta(days=1)
    assert pf._pending(path,tomorrow,plan)[1]==dict(sync=tomorrow,organize=tomorrow)
