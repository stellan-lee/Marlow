from datetime import datetime, timezone
from types import SimpleNamespace
import time
import pytest
from agent import teams_sync as sync, teams_history, teams_reader

T = "Sample Lab / Orbit 星环"
P = "Toybox / Lobby"
BASE = teams_reader.GRAPH
NOW = int(time.time())


def iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def msg(mid, ts, text="能耗记录", reply=None, **fields):
    return {
        "id": mid,
        "messageType": "message",
        "createdDateTime": iso(ts),
        "body": {"content": text},
        "from": {"user": {"displayName": "Mia"}},
        "replyToId": reply,
        "replies": [],
        **fields,
    }


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = {
        "tenant": "t",
        "user": "u",
        "channels": {T: {"id": "d", "team": "e"}, P: {"id": "g", "team": "p"}},
    }
    for module in [teams_reader, teams_history]:
        monkeypatch.setattr(module, "settings", lambda home: config)
    monkeypatch.setattr(teams_reader, "_token", lambda cfg: "fake")
    home = tmp_path
    path, owner, _ = teams_history._scope(home)
    path.parent.mkdir()
    with teams_history.memory_backend.load_engine().Engine(path, owner) as engine:
        engine.observe(
            T + ":30", T + ":30", "Mia", "权限申请", project=T, occurred=NOW - 10000
        )
    sync.seed(home, NOW - 20000, NOW - 5000)
    pages = {}
    seen = []

    def read(url, cfg, auth):
        seen.append(url)
        key = "d" if "/channels/d/" in url else "g" if "/channels/g/" in url else url
        result = pages[key]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(teams_reader, "_get", read)
    pages["g"] = {"value": []}

    def run():
        return sync.sync(home, authorized=lambda: True)

    return SimpleNamespace(home=home, pages=pages, seen=seen, run=run)


def test_long_threads_old_posts_paging_and_repeat(env):
    env.pages.update(
        {
            "d": {
                "value": [
                    msg(
                        "10",
                        NOW - 25000,
                        "旧表",
                        **{"replies@odata.nextLink": BASE + "r"},
                    )
                ],
                "@odata.nextLink": BASE + "roots",
            },
            BASE + "r": {
                "value": [msg("11", NOW - 10500, reply="10")],
                "@odata.nextLink": BASE + "more",
            },
            BASE + "more": {
                "value": [
                    msg(
                        "12",
                        NOW - 100,
                        "<p>验证完成</p><img src='a'>",
                        reply="10",
                        body={
                            "contentType": "html",
                            "content": "<p>验证完成</p><img src='a'>",
                        },
                    )
                ]
            },
            BASE + "roots": {
                "value": [
                    msg("20", NOW - 200, "复测"),
                    msg("21", NOW - 11000),
                    msg(
                        "22",
                        NOW - 20000,
                        **{"replies@odata.nextLink": BASE + "ancient"},
                    ),
                ],
                "@odata.nextLink": BASE + "notneeded",
            },
        }
    )
    r = env.run()
    assert r["status"] == "ok" and r["added"] == 3
    assert BASE + "ancient" not in env.seen and BASE + "notneeded" not in env.seen
    with sync._connect(env.home) as e:
        assert e.event(T + ":10")["kind"] == "quote"
        assert e.event(T + ":12")["body"] == "验证完成"
        assert e.event(T + ":12")["session"] == T + ":10" and not e.event(T + ":11")
    assert env.run()["added"] == 0


def test_edited_then_deleted_never_revived(env):
    env.pages["d"] = {
        "value": [msg("30", NOW - 10000, "验收完成", lastEditedDateTime=iso(NOW - 30))]
    }
    assert env.run()["updated"] == 1
    with sync._connect(env.home) as e:
        rev = e.event(T + ":30")["rev"]
        assert rev > 1
        e.observe(
            "digest",
            T + ":30",
            "Marlow",
            "验收",
            project=T,
            kind="model",
            derived_from={T + ":30": rev},
        )
    env.pages["d"] = {"value": [msg("30", NOW - 10000, deletedDateTime=iso(NOW - 2))]}
    assert env.run()["deleted"] == 1
    with sync._connect(env.home) as e:
        assert not e.event(T + ":30") and not e.event("digest")
    env.pages["d"] = {
        "value": [msg("30", NOW - 10000, "过时", lastEditedDateTime=iso(NOW - 30))]
    }
    assert not env.run()["added"]


def test_partial_does_not_skip_on_failure(env):
    env.pages["d"] = {"value": [msg("31", NOW - 100)], "@odata.nextLink": BASE + "fail"}
    env.pages[BASE + "fail"] = teams_reader.GraphError(503)
    assert env.run()["status"] == "partial"
    with sync._connect(env.home) as e:
        positions = dict(
            e.db.execute("select project,through from teams_sync_positions")
        )
        assert positions[T] == NOW - 5000 and positions[P] > NOW - 5000
        assert not e.event(T + ":31")
    env.pages[BASE + "fail"] = {"value": []}
    assert env.run()["added"] == 1
    sync.seed(env.home, NOW - 20000, NOW - 5000)
    with sync._connect(env.home) as e:
        assert (
            e.one("select through from teams_sync_positions where project=?", T)[0]
            > NOW - 5000
        )


def test_wrong_parent_unsafe_link_and_stop(env):
    assert (
        sync.sync(env.home, authorized=lambda: False)["status"] == "error"
        and not env.seen
    )
    env.pages["d"] = {
        "value": [msg("40", NOW - 100, replies=[msg("41", NOW - 20, reply="999")])]
    }
    assert env.run()["status"] == "partial"
    env.pages["d"] = {"value": [], "@odata.nextLink": "https://example.org/danger"}
    assert env.run()["status"] == "partial"
    assert all(u.startswith(BASE) for u in env.seen)
