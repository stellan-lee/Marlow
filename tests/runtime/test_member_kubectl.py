"""The host launch, responses and administrator are entirely simulated."""
import asyncio
import json
import shlex
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from agent import codex_environment, codex_execution, member_kubectl as kube, member_tasks
from gateway.group_approval import group_turn
from gateway.platforms.telegram import _format_terminal_action_intent_html
from tests.gateway.test_group_approval import Runner
from tools import approval


REQUEST = ("kubectl create certificate app-cert -n apps --dns-name app.example.org "
           "--issuer ca --issuer-kind ClusterIssuer --secret-name app-tls")


@pytest.fixture
def host(tmp_path, monkeypatch):
    config = tmp_path / ".kube/config"
    config.parent.mkdir()
    config.write_text("current-context: target\nusers: [private-value]\n")
    binary = tmp_path / "kubectl"
    binary.touch(mode=0o700)
    monkeypatch.setattr(kube, "_BINARIES", (binary,))
    monkeypatch.setattr(kube, "_POLL_DELAYS", ())
    monkeypatch.setattr(kube, "_start_watch", Mock())
    env = {"HOME": str(tmp_path), "PATH": "/bin"}
    monkeypatch.setattr(codex_environment, "host_tool_env", lambda: env)
    monkeypatch.setattr(codex_execution, "require_member_context", Mock())
    monkeypatch.setattr(member_tasks, "task_scope", lambda a: str(a.profile))
    notice = Mock()
    monkeypatch.setattr(member_tasks, "notify_failure", notice)
    proc = Mock(return_value=NS(returncode=0, stdout=""))
    monkeypatch.setattr(kube, "subprocess", NS(run=proc, TimeoutExpired=kube.subprocess.TimeoutExpired))
    agent = NS(profile=tmp_path, _shared_member=True, environment=NS(unrestricted_execution=False),
               _closed=False, _interrupt_requested=False, _dispatched_write=False)
    return NS(agent=agent, binary=binary, config=config, proc=proc, env=env, notice=notice)


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["once", "deny"])
async def test_review_exact_host_create(host, choice, monkeypatch):
    monkeypatch.setattr("agent.shared_access.enabled", lambda profile: True)
    reviews = []

    async def send(**kwargs):
        assert host.proc.call_count == 1
        assert "--ignore-not-found" in host.proc.call_args.args[0]
        intent = kwargs["action_intent"]
        review = intent["parameters"]["command"]
        reviews.append(review)
        argv, manifest = review.split("\nstdin:\n")
        assert "--context target" in argv
        assert "private-value" not in review
        card = _format_terminal_action_intent_html(
            title="Review", action_intent=intent, description=kwargs["description"])
        assert "app-tls" in card and "app.example.org" in card and "target" in card
        claim = json.loads(manifest)
        assert claim["metadata"] == {"namespace": "apps", "name": "app-cert"}
        assert claim["spec"] == {"dnsNames": ["app.example.org"], "secretName": "app-tls",
                                 "issuerRef": {"kind": "ClusterIssuer", "name": "ca"}}
        claim["metadata"]["annotations"] = {"hidden": "private-value"}
        claim["metadata"].update(uid="ours", generation=1, resourceVersion="10")
        host.proc.side_effect = [_response(None), _response(claim), _response(claim)]
        assert approval.resolve_gateway_approval(
            kwargs["session_key"], choice, request_id=kwargs["request_id"]) == 1
        return NS(success=True)

    runner = Runner(NS(send_exec_approval=AsyncMock(side_effect=send)))
    loop = asyncio.get_running_loop()

    def perform():
        with group_turn(NS(_message_handler=runner.handle), "member", "group", loop):
            return kube.execute_kubectl(host.agent, REQUEST)

    if choice == "deny":
        with pytest.raises(PermissionError):
            await asyncio.to_thread(perform)
        assert host.proc.call_count == 1
        assert not host.agent._dispatched_write
    else:
        result = await asyncio.to_thread(perform)
        assert result["exitCode"] == 0 and "private-value" not in str(result)
        assert "app-tls" in result["stdout"]
        assert host.agent._dispatched_write
        argv, manifest = reviews[0].split("\nstdin:\n")
        assert host.proc.call_count == 4
        call = host.proc.call_args_list[2]
        assert call.args[0] == shlex.split(argv) and call.kwargs["input"] == manifest
        assert "--ignore-not-found" in host.proc.call_args.args[0]
    assert len(reviews) == 1


@pytest.mark.parametrize("command", [
    "kubectl get secret -n apps", "kubectl get certificate -n apps --kubeconfig config",
    "kubectl get pods -n apps -o yaml", "kubectl get pods -n apps && ls",
    "kubectl get pods -n apps --namespace elsewhere", "kubectl get namespaces -n apps",
    "kubectl get pods -n apps --raw=/", "kubectl get ingress -n apps $(hostname)",
    "kubectl apply -f -", "kubectl get pods", "kubectl get namespaces;id",
    REQUEST.replace("app.example.org", "*.example.org"),
    REQUEST.replace("app.example.org", "--help"), REQUEST + " --issuer alt",
    REQUEST.replace("ClusterIssuer", "ArbitraryKind"), REQUEST.replace(" -n apps", ""),
])
def test_invalid_request_before_approval(host, monkeypatch, command):
    review = Mock()
    monkeypatch.setattr(codex_execution, "approve_operation", review)
    with pytest.raises(PermissionError):
        kube.execute_kubectl(host.agent, command)
    review.assert_not_called()
    host.proc.assert_not_called()


@pytest.mark.parametrize("change", ["context", "credentials", "binary", "cancel"])
def test_never_run_after_target_change_or_cancel(host, change, monkeypatch):
    def approve(*_):
        if change == "context":
            host.config.write_text("current-context: other")
        elif change == "credentials":
            host.config.write_text("current-context: target\nusers: [changed]")
        elif change == "binary":
            host.binary.write_text("replacement")
        else:
            host.agent._interrupt_requested = True
    monkeypatch.setattr(codex_execution, "approve_operation", approve)
    assert kube.execute_kubectl(host.agent, REQUEST)["exitCode"] == 1
    host.notice.assert_called_once()
    assert host.proc.call_count == 1
    assert not host.agent._dispatched_write


def test_query_filters_annotations_without_approval(host, monkeypatch):
    review = Mock()
    monkeypatch.setattr(codex_execution, "approve_operation", review)
    host.proc.return_value.stdout = json.dumps({"kind": "Ingress", "metadata": {
        "name": "app", "annotations": {"key": "private-value"}}, "spec": {
            "rules": [{"host": "app.example.org"}], "tls": [{"secretName": "app-tls"}]}})
    for _ in range(2):
        result = kube.execute_kubectl(host.agent, "kubectl -n apps get ingress app")
        assert "private-value" not in str(result)
        assert "app.example.org" in result["stdout"] and "app-tls" in result["stdout"]
        assert "get" in host.proc.call_args.args[0]
    review.assert_not_called()
    assert host.proc.call_count == 2
    assert not host.agent._dispatched_write


@pytest.mark.parametrize("failure", ["error", "timeout", "unexpected"])
def test_uncertain_create_never_replayed(host, monkeypatch, failure):
    monkeypatch.setattr(codex_execution, "approve_operation", Mock())
    if failure == "error":
        outcome = NS(returncode=1, stderr="private-value")
    elif failure == "timeout":
        outcome = kube.subprocess.TimeoutExpired("private-value", 20)
    else:
        outcome = _response({"kind":"Secret","metadata":{"name":"private-value"}})
    host.proc.side_effect = [_response(None), _response(None), outcome, _response(None)]
    result = kube.execute_kubectl(host.agent, REQUEST)
    assert result["exitCode"] != 0 and "private-value" not in str(result)
    assert result["success"] is False
    assert "避免重复" in host.agent._member_notice
    assert host.agent._dispatched_write
    assert kube.execute_kubectl(host.agent, REQUEST)["exitCode"] == 1
    assert host.proc.call_count == 4
    host.notice.assert_called_once()
    assert "private-value" not in str(host.notice.call_args)

def test_missing_context_blocks_even_target_discovery(host, monkeypatch):
    monkeypatch.setattr(codex_execution, "require_member_context", Mock(side_effect=PermissionError))
    target = Mock()
    monkeypatch.setattr(kube, "_target", target)
    with pytest.raises(PermissionError):
        kube.execute_kubectl(host.agent, "kubectl get namespaces")
    target.assert_not_called()
    host.proc.assert_not_called()


@pytest.mark.parametrize("missing", ["config", "binary"])
def test_missing_host_dependency_safe_failure(host, monkeypatch, missing):
    getattr(host, missing).unlink()
    review = Mock()
    monkeypatch.setattr(codex_execution, "approve_operation", review)
    with pytest.raises(PermissionError):
        kube.execute_kubectl(host.agent, "kubectl get namespaces")
    review.assert_not_called()
    host.proc.assert_not_called()
    assert "未执行" in host.agent._member_notice


def test_wildcard_in_existing_certificates(host, monkeypatch):
    monkeypatch.setattr(codex_execution, "approve_operation", Mock())
    host.proc.return_value.stdout = json.dumps({"kind": "List", "items": [{
        "kind": "Certificate", "metadata": {"name": "app"},
        "spec": {"secretName": "app-tls", "dnsNames": ["*.example.org"],
                 "issuerRef": {"name": "ca"}}}]})
    result = kube.execute_kubectl(host.agent, "kubectl -n apps get certificates")
    assert "*.example.org" in result["stdout"]


def _response(obj):
    return NS(returncode=0, stdout=json.dumps(obj) if obj else "")


def _cert(failed=False):
    cert = json.loads(kube._plan(REQUEST)[1])
    cert["metadata"].update(uid="ours", generation=1, resourceVersion="22")
    if failed:
        cert["status"] = {"conditions": [
            {"type": "Issuing", "status": "False", "observedGeneration": 1, "reason": "Denied"},
        ]}
    return cert


QUERY = "kubectl get certificate app-cert -n apps"


def test_pending_then_denied_compensates_once(host, monkeypatch):
    review = Mock()
    monkeypatch.setattr(codex_execution, "approve_operation", review)
    cert = _cert()
    host.proc.side_effect = list(map(_response, [
        None, None, cert, cert, cert, _cert(True), {"kind": "Status"}, None, _cert(True),
    ]))
    assert kube.execute_kubectl(host.agent, REQUEST)["exitCode"] == 0
    assert kube.execute_kubectl(host.agent, REQUEST)["alreadyExists"]
    review.assert_called_once()
    host.notice.assert_not_called()
    later = NS(**vars(host.agent))
    assert kube.execute_kubectl(later, QUERY)["exitCode"] == 1
    assert "已撤销" in later._member_notice
    kube.execute_kubectl(later, QUERY)
    review.assert_called_once()
    host.notice.assert_called_once()
    deletes = [c for c in host.proc.call_args_list if "delete" in c.args[0]]
    assert len(deletes) == 1
    assert json.loads(deletes[0].kwargs["input"])["preconditions"] == {
        "uid": "ours", "resourceVersion": "22"}
    assert json.loads(deletes[0].kwargs["input"])["propagationPolicy"] == "Orphan"


@pytest.mark.parametrize("change", ["uid", "spec", "stale", "actor", "expired", "issued", "pending"])
def test_unsafe_or_unrelated_never_compensated(host, monkeypatch, change):
    monkeypatch.setattr(codex_execution, "approve_operation", Mock())
    failed = _cert(True)
    host.proc.side_effect = [_response(None), _response(None), _response(_cert()), _response(_cert())]
    kube.execute_kubectl(host.agent, REQUEST)
    if change == "uid":
        failed["metadata"]["uid"] = "replacement"
    elif change == "spec":
        failed["spec"]["secretName"] = "other"
    elif change == "stale":
        failed["status"]["conditions"][0]["observedGeneration"] = 0
    elif change == "actor":
        monkeypatch.setattr(member_tasks, "task_scope", lambda a: "other actor")
    elif change == "expired":
        monkeypatch.setattr(kube, "time", NS(monotonic=lambda: float("inf")))
    elif change == "issued":
        failed["status"]["revision"] = 1
    else:
        failed["status"]["conditions"][0]["status"] = "True"
    host.proc.side_effect = [_response(failed)]
    kube.execute_kubectl(host.agent, QUERY)
    assert host.proc.call_count == 5


@pytest.mark.parametrize("exists_before", [True, False])
def test_existing_resource_never_changed(host, monkeypatch, exists_before):
    review = Mock()
    monkeypatch.setattr(codex_execution, "approve_operation", review)
    host.proc.side_effect = ([_response(None)] if not exists_before else []) + [_response(_cert(True))]
    kube.execute_kubectl(host.agent, REQUEST)
    assert review.call_count == int(not exists_before)
    assert all("get" in call.args[0] for call in host.proc.call_args_list)
    assert not host.agent._dispatched_write


def test_conflicting_delete_reports_uncertainty(host, monkeypatch):
    monkeypatch.setattr(codex_execution, "approve_operation", Mock())
    host.proc.side_effect = [_response(None), _response(None), _response(_cert()), _response(_cert(True)),
                             NS(returncode=1, stderr="sensitive")]
    result = kube.execute_kubectl(host.agent, REQUEST)
    assert not result["success"]
    assert "未能确认" in host.agent._member_notice
    host.notice.assert_called_once()
    assert "sensitive" not in str(host.notice.call_args)


def test_real_client_sends_delete_preconditions_to_loopback_only(tmp_path, monkeypatch):
    """kubectl must forward DeleteOptions, not just the raw URI."""
    if not any(p.is_file() for p in kube._BINARIES):
        pytest.skip("No host kubectl")
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_DELETE(self):
            if self.headers.get("Transfer-Encoding") == "chunked":
                chunks = []
                while size := int(self.rfile.readline(), 16):
                    chunks.append(self.rfile.read(size))
                    self.rfile.readline()
                self.rfile.readline()
                payload = b"".join(chunks)
            else:
                payload = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            requests.append((self.path, json.loads(payload)))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"kind":"Status"}')

        def log_message(self, *_):
            pass

    monkeypatch.setattr(codex_execution, "require_member_context", Mock())
    monkeypatch.setattr(member_tasks, "notify_failure", Mock())
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    monkeypatch.setattr(codex_environment, "host_tool_env", lambda: env)
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        config = tmp_path / ".kube" / "config"
        config.parent.mkdir()
        config.write_text(json.dumps({
            "apiVersion": "v1", "kind": "Config", "current-context": "fake",
            "clusters": [{"name": "local", "cluster": {"server": f"http://127.0.0.1:{server.server_port}"}}],
            "contexts": [{"name": "fake", "context": {"cluster": "local"}}],
        }))
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            target = kube._target(env)
            key = ("test", target[2], "apps", "app-cert")
            agent = NS(_closed=False, _interrupt_requested=False)
            monkeypatch.setattr(kube, "_read_cert", Mock(return_value=None))
            monkeypatch.setitem(kube._receipts, key, (float("inf"), kube._identity(_cert(), *key[-2:])))
            kube._observe(agent, env, target, key, _cert(True))
        finally:
            server.shutdown()
            worker.join()
    assert len(requests) == 1
    assert requests[0][0].partition("?")[0] == "/apis/cert-manager.io/v1/namespaces/apps/certificates/app-cert"
    assert requests[0][1]["preconditions"] == {"uid": "ours", "resourceVersion": "22"}
    assert requests[0][1]["propagationPolicy"] == "Orphan"


@pytest.mark.parametrize("final", ["ready", "pending", "denied", "transient", "cancel"])
def test_bounded_follow_up(host, monkeypatch, final):
    review = Mock()
    monkeypatch.setattr(codex_execution, "approve_operation", review)
    monkeypatch.setattr(kube, "_POLL_DELAYS", (3, 3, 3))
    sleep = Mock()
    monkeypatch.setattr(kube, "time", NS(monotonic=lambda: 1, sleep=sleep))
    cert, later = _cert(), _cert()
    if final == "ready":
        later["status"] = {"conditions": [{"type": "Ready", "status": "True"}]}
    if final in ("denied", "transient"):
        later = _cert(True)
        if final == "transient":
            later["status"]["conditions"][0]["reason"] = "Failed"
    if final == "cancel":
        sleep.side_effect = lambda _: setattr(host.agent, "_interrupt_requested", True)
    responses = [None, None, cert, cert, later]
    responses += [{"kind": "Status"}, None] if final == "denied" else [later, later]
    host.proc.side_effect = list(map(_response, responses))
    result = kube.execute_kubectl(host.agent, REQUEST)
    review.assert_called_once()
    if final in ("pending", "transient"):
        assert sleep.call_count == 3
        assert result["pending"] is True
        host.notice.assert_not_called()
    else:
        sleep.assert_called_once_with(3)
        if final == "ready":
            assert "True" in result["stdout"]
            host.notice.assert_not_called()
        elif final == "denied":
            assert "已撤销" in host.agent._member_notice
            host.notice.assert_called_once()
        else:
            assert host.proc.call_count == 4
            assert result["success"] is False
            host.notice.assert_called_once()


@pytest.mark.parametrize("outcome", ["late_denial", "ready", "deadline", "changed", "revoked"])
def test_pending_automatically_finishes_after_turn(host, monkeypatch, outcome):
    monkeypatch.setattr("agent.shared_access.enabled", lambda _: outcome != "revoked")
    monkeypatch.setattr(codex_execution, "approve_operation", Mock())
    created = _cert()
    final = _cert(outcome == "late_denial")
    if outcome == "ready":
        final["status"] = {"conditions": [{"type": "Ready", "status": "True"}]}
    if outcome == "changed":
        final["metadata"]["uid"] = "other"
    host.proc.side_effect = list(map(_response, [
        None, None, created, created, final, {"kind": "Status"}, None,
    ]))
    assert kube.execute_kubectl(host.agent, REQUEST)["pending"]
    _, key, receipt, env, target = kube._start_watch.call_args.args
    watcher = kube._FollowUp(host.agent.profile, key, receipt, Mock())
    host.agent._closed = True
    now = [receipt[0] - 21]
    monkeypatch.setattr(kube, "time", NS(monotonic=lambda: now[0],
                                       sleep=lambda n: now.__setitem__(0, now[0] + n)))
    kube._watch(watcher, env, target)
    assert key not in kube._receipts
    deletes = [c for c in host.proc.call_args_list if "delete" in c.args[0]]
    assert len(deletes) == int(outcome == "late_denial")
    if outcome == "ready":
        host.notice.assert_not_called()
    else:
        host.notice.assert_called_once()
        assert ("已撤销" in host.notice.call_args.args[1]) == (outcome == "late_denial")
    with pytest.raises(PermissionError):
        watcher.check(["create", "-f", "-"], "{}")
