import json
import pytest
from agent import teams_reader as reader
from run_agent import AIAgent

CHANNELS = ["Toybox / Sample Board", "Toybox / Sketch"]


@pytest.fixture
def profile(monkeypatch, tmp_path):
    monkeypatch.setenv("MARLOW_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "memory:\n  personal_assistant: {enabled: true, shared_knowledge: true}\n"
    )
    (tmp_path / "teams").mkdir()
    path = tmp_path / "teams/connector.json"
    uid = "11111111-2222-3333-4444-555555555555"
    path.write_text(
        json.dumps(
            dict(
                client_id="20000000-0000-4000-8000-000000000002",
                tenant=uid,
                user=uid,
                channels={
                    k: dict(team=uid, id=f"19:{i}@thread.tacv2")
                    for i, k in enumerate(CHANNELS)
                },
            )
        )
    )
    path.chmod(0o600)
    return tmp_path


@pytest.mark.parametrize("platform", ["telegram", "teams", "feishu"])
def test_member_visibility(profile, platform):
    a = AIAgent(
        platform=platform,
        shared_member=True,
        conversation_shared=True,
        conversation_persistence_policy="none",
    )
    try:
        assert not a._tool_can_write("teams_read", {})
        a._business_uncertain = True
        assert len(
            json.loads(a._dispatch_business_tool("teams_read", {}))["channels"]
        ) == len(CHANNELS)
        (profile / "teams/connector.json").unlink()
        assert "error" in json.loads(a._dispatch_business_tool("teams_read", {}))
    finally:
        a.close()


def test_bad_inputs_never_touch_graph(profile, monkeypatch):
    monkeypatch.setattr(
        reader, "_token", lambda *a: pytest.fail("unexpected credential request")
    )
    for args in [
        {"channel": "Forbidden / Archive"},
        {"chat": "dm"},
        {"channel": CHANNELS[0], "thread_id": "../me"},
        {"channel": CHANNELS[0], "cursor": "https://graph.microsoft.com/v1.0/me"},
        {"channel": CHANNELS[0], "method": "POST"},
    ]:
        assert "error" in json.loads(reader.read(profile, args))
    with pytest.raises(ValueError):
        reader._get("https://example.test/", {}, ["test"])
    monkeypatch.setattr("agent.shared_access.enabled", lambda h: False)
    with pytest.raises(PermissionError):
        reader.read(profile, {})


def test_pages_bound_and_content_filtered(profile, monkeypatch):
    monkeypatch.setattr(reader, "_token", lambda c: "fake")

    def msg(i, s):
        return dict(
            id=str(i),
            messageType="message",
            createdDateTime="2026-01-01T00:00:00Z",
            body={"content": s, "contentType": "html"},
        )

    root = dict(
        msg(12, "<p>任务</p><script>bad</script>"),
        replies=[
            dict(msg(13, "结果"), replyToId="12"),
            dict(msg(14, "密码 abc"), replyToId="12"),
            dict(msg(15, "wrong-parent"), replyToId="18"),
            dict(msg(16, "deleted"), deletedDateTime="t", replyToId="12"),
        ],
    )
    pages = [{"value": [root], "@odata.nextLink": reader.GRAPH + "next"}, {"value": []}]
    monkeypatch.setattr(reader, "_get", lambda *a: pages.pop(0))
    data = reader._read(profile, {"channel": CHANNELS[0]})
    (d,) = data["discussions"]
    assert d["post"]["text"] == "任务"
    assert [r["text"] for r in d["reply_preview"]] == ["结果"]
    cursor = data["next_cursor"]
    for args in [
        dict(channel=CHANNELS[1]),
        dict(channel=CHANNELS[0], thread_id="12"),
    ]:
        with pytest.raises(ValueError):
            reader._read(profile, dict(args, cursor=cursor))
    assert (
        reader._read(profile, dict(channel=CHANNELS[0], cursor=cursor))["discussions"]
        == []
    )


def test_no_external_error_details(profile, monkeypatch):
    def error(cfg):
        raise RuntimeError("sensitive dependency detail")

    monkeypatch.setattr(reader, "_token", error)
    result = reader.read(profile, dict(channel=CHANNELS[0]))
    assert "error" in result and "sensitive" not in result


def test_missing_config_and_unshared(profile):
    (profile / "teams/connector.json").chmod(0o644)
    assert reader.tool(profile) is None
    a = AIAgent(
        platform="teams", conversation_persistence_policy="none", enabled_toolsets=[]
    )
    try:
        assert "teams_read" not in a.valid_tool_names
        with pytest.raises(PermissionError):
            a._dispatch_business_tool("teams_read", {})
    finally:
        a.close()


@pytest.mark.parametrize("mid", ["10", "11"])
def test_read_entire_long_post_or_reply(profile, monkeypatch, mid):
    source = "开头" + "a " * 8000 + "尾标记"

    def fake(url, cfg, auth):
        assert url.endswith("/messages/10" + ("/replies/11" if mid == "11" else ""))
        return dict(
            id=mid,
            messageType="message",
            createdDateTime="now",
            replyToId=None if mid == "10" else "10",
            body={"content": source},
        )

    monkeypatch.setattr(reader, "_get", fake)
    monkeypatch.setattr(reader, "_token", lambda c: "fake")
    args = dict(channel=CHANNELS[0], thread_id="10", message_id=mid)
    output = ""
    for _ in range(4):
        page = reader._read(profile, args)
        output += page["message"]["text"]
        if "next_offset" not in page:
            break
        args["offset"] = page["next_offset"]
    assert output == source
    for bad in [dict(offset=-1), dict(message_id="../me"), dict(cursor="arbitrary")]:
        with pytest.raises(ValueError):
            reader._read(profile, {**args, **bad})


def test_dynamic_allowlist_and_missing_config(profile, monkeypatch):
    path = profile / "teams/connector.json"
    config = json.loads(path.read_text())
    original = reader.tool(profile)["function"]["parameters"]["properties"]["channel"]
    assert original["enum"] == CHANNELS
    del config["channels"][CHANNELS[1]]
    path.write_text(json.dumps(config))
    current = reader.tool(profile)["function"]["parameters"]["properties"]["channel"]
    assert current["enum"] == CHANNELS[:1]
    assert reader._read(profile, {})["channels"] == CHANNELS[:1]
    monkeypatch.setattr(reader, "_token", lambda *a: pytest.fail("credential request"))
    with pytest.raises(ValueError):
        reader._read(profile, {"channel": CHANNELS[1]})
    del config["client_id"]
    path.write_text(json.dumps(config))
    assert reader.tool(profile) is None
    path.unlink()
    assert reader.tool(profile) is None


@pytest.mark.parametrize(
    "bad",
    [
        "empty",
        "duplicate_id",
        "duplicate_key",
        "duplicate_label",
        "control",
        "separator",
        "bad_id",
        "bad_team",
        "bad_client",
    ],
)
def test_invalid_config_cannot_register_tools(profile, bad):
    path = profile / "teams/connector.json"
    config = json.loads(path.read_text())
    channels = config["channels"]
    row = channels[CHANNELS[1]]
    if bad == "empty":
        channels.clear()
    elif bad == "duplicate_id":
        row["id"] = channels[CHANNELS[0]]["id"]
    elif bad == "duplicate_label":
        channels[CHANNELS[0].upper()] = channels.pop(CHANNELS[1])
    elif bad == "control":
        channels["Toybox / x\nunsafe"] = channels.pop(CHANNELS[1])
    elif bad == "separator":
        channels["Toybox / x / y"] = channels.pop(CHANNELS[1])
    elif bad == "bad_id":
        row["id"] = "19:../me@thread.tacv2"
    elif bad == "bad_team":
        row["team"] = "../me"
    elif bad == "bad_client":
        config["client_id"] = "bad"
    raw = json.dumps(config)
    if bad == "duplicate_key":
        raw = raw.replace(CHANNELS[1], CHANNELS[0])
    path.write_text(raw)
    assert reader.tool(profile) is None


def test_authority_and_client_selected_by_profile(profile, monkeypatch):
    import sys
    from types import SimpleNamespace

    cfg = reader.settings(profile)
    monkeypatch.setitem(
        sys.modules,
        "msal",
        SimpleNamespace(
            PublicClientApplication=lambda app, **kw: (app, kw["authority"])
        ),
    )
    assert reader._client(cfg, None) == (
        cfg["client_id"],
        "https://login.microsoftonline.com/" + cfg["tenant"],
    )
