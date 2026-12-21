"""Scoped Kubernetes reads and one approved cert-manager task, without a host shell."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import threading
import time

import yaml

GUIDE = """Kubernetes reads do not require approval. Submit one command at a time. Use kubectl get RESOURCE [NAME] -n NAMESPACE (ingresses, certificates,
issuers, services, deployments, pods), or kubectl get clusterissuers or namespaces.
For a new cert-manager Certificate use this Marlow shorthand, with explicit values:
kubectl create certificate NAME -n NAMESPACE --dns-name DNS --issuer NAME --issuer-kind ClusterIssuer --secret-name NAME
Issuer is also supported. The host asks once per creation and verifies it. Pending is not failure.
For follow-ups use kubectl get certificate NAME -n NAMESPACE, never create again.
Only share the Secret name. Never read Secret contents or private keys. Never retry a
declined or uncertain operation."""

_BINARIES = (Path("/opt/homebrew/bin/kubectl"), Path("/usr/local/bin/kubectl"))
_RESOURCES = {
    "ingress": "ingresses.networking.k8s.io", "certificate": "certificates.cert-manager.io",
    "issuer": "issuers.cert-manager.io", "clusterissuer": "clusterissuers.cert-manager.io",
    "namespace": "namespaces", "service": "services", "deployment": "deployments.apps",
    "pod": "pods",
}
_LABEL = r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?"
_NAME = re.compile(rf"{_LABEL}(?:\.{_LABEL})*")


def _name(value):
    if not isinstance(value, str) or len(value) > 253 or not _NAME.fullmatch(value):
        raise ValueError
    return value


def _dns(value):
    # A listing may include existing wildcard certificates or ingress rules.
    _name(value.removeprefix("*."))
    return value


def _plan(command):
    words = command.split()
    if not words or words.pop(0) != "kubectl" or not command.isprintable():
        raise ValueError
    flags = {}
    args = []
    while words:
        word = words.pop(0)
        if not word.startswith("-"):
            args.append(word)
            continue
        flag, sep, value = word.partition("=")
        if flag == "--namespace":
            flag = "-n"
        if flag in flags or (not sep and not words):
            raise ValueError
        flags[flag] = value if sep else words.pop(0)
    ns = flags.pop("-n", None)
    if ns is not None and not re.fullmatch(_LABEL, ns):
        raise ValueError
    scope = ["-n", ns] if ns else []
    if len(args) in (2, 3) and args[0] == "get":
        resource = next((full for key, full in _RESOURCES.items()
                         if args[1] in {key, full, full.split(".")[0]}), None)
        cluster = resource in {"clusterissuers.cert-manager.io", "namespaces"}
        if not resource or cluster == bool(ns) or flags not in ({}, {"-o": "json"}):
            raise ValueError
        return ["get", resource, *map(_name, args[2:]), *scope, "-o", "json"], None
    if (len(args) != 3 or args[:2] != ["create", "certificate"] or not ns
            or set(flags) != {"--dns-name", "--issuer", "--issuer-kind", "--secret-name"}
            or flags["--issuer-kind"] not in ("Issuer", "ClusterIssuer")):
        raise ValueError
    certificate = {
        "apiVersion": "cert-manager.io/v1", "kind": "Certificate",
        "metadata": {"namespace": ns, "name": _name(args[2])},
        "spec": {
            "secretName": _name(flags["--secret-name"]),
            "dnsNames": [_name(flags["--dns-name"])],
            "issuerRef": {"name": _name(flags["--issuer"]), "kind": flags["--issuer-kind"]},
        },
    }
    return ["create", "-f", "-", *scope, "-o", "json"], json.dumps(certificate)


def _target(env):
    binary = next((p.resolve(strict=True) for p in _BINARIES if p.is_file()
                   and os.access(p, os.X_OK)), None)
    if not binary:
        raise FileNotFoundError
    config = Path(env["HOME"]) / ".kube" / "config"
    raw = config.read_bytes()
    context = yaml.safe_load(raw)["current-context"]
    if not isinstance(context, str) or not re.fullmatch(r"[\w@.:/+-]{1,256}", context):
        raise ValueError
    info = binary.stat()
    identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return [str(binary), "--kubeconfig", str(config), "--context", context,
            "--request-timeout=20s"], identity, hashlib.sha256(raw).digest()


def _summary(item):
    """No arbitrary metadata, spec, messages, command output or Secret data."""
    meta = item["metadata"]
    row = {"name": _name(meta["name"]), "kind": item["kind"]}
    if row["kind"] not in ("Ingress", "Certificate", "Issuer", "ClusterIssuer",
                           "Namespace", "Service", "Deployment", "Pod"):
        raise ValueError
    if "namespace" in meta:
        row["namespace"] = _name(meta["namespace"])
    spec, status = item.get("spec", {}), item.get("status", {})
    if row["kind"] == "Ingress":
        row["hosts"] = [_dns(rule["host"]) for rule in spec.get("rules", []) if rule.get("host")]
        row["tlsSecrets"] = [_name(t["secretName"]) for t in spec.get("tls", []) if t.get("secretName")]
    elif row["kind"] == "Certificate":
        row["secretName"] = _name(spec["secretName"])
        row["dnsNames"] = [_dns(d) for d in spec.get("dnsNames", [])]
        row["issuer"] = _name(spec["issuerRef"]["name"])
    for condition in status.get("conditions", []):
        if condition.get("type") in ("Ready", "Available") and condition.get("status") in ("True", "False", "Unknown"):
            row[condition["type"]] = condition["status"]
    return row


# Approval is consumed by create. The only remaining authority is compensation
# for this exact resource, for the originating requester, for up to 15 minutes.
_POLL_DELAYS = (3, 3, 3)
_receipts = {}
_creating = set()
_lock = threading.Lock()
_ERRORS = (OSError, subprocess.TimeoutExpired, AttributeError, KeyError, TypeError,
           ValueError, yaml.YAMLError)


@dataclass
class _FollowUp:
    """No session, model or arbitrary terminal access after the turn closes."""
    profile: Path
    key: tuple
    receipt: tuple
    failure_delivery: object

    def check(self, args, data):
        from agent.shared_access import enabled

        ns, name = self.key[-2:]
        if not enabled(self.profile) or time.monotonic() >= self.receipt[0]:
            raise PermissionError("Follow-up authorization expired")
        if not data and args == _cert_query(ns, name):
            return
        path = f"/apis/cert-manager.io/v1/namespaces/{ns}/certificates/{name}"
        if args == ["delete", "--raw", path, "-f", "-"]:
            options = json.loads(data)
            conditions = options["preconditions"]
            if (conditions["uid"] == self.receipt[1][0] and conditions["resourceVersion"]
                    and options["propagationPolicy"] == "Orphan"):
                return
        raise PermissionError("Operation outside approved certificate task")


def _watch(watch, env, target):
    key, receipt = watch.key, watch.receipt
    ns, name = key[-2:]
    reason = "跟进期内未能确认签发结果，未自动撤销，请核查状态。"
    while True:
        with _lock:
            if _receipts.get(key) is not receipt:
                return
        remaining = receipt[0] - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(20, remaining))
        with _lock:
            if _receipts.get(key) is not receipt:
                return
        try:
            current = _read_cert(watch, env, target, ns, name)
            if not current or _identity(current, ns, name) != receipt[1]:
                reason = "申请已不存在或已变更，停止跟进，未自动撤销。"
                break
            _observe(watch, env, target, key, current)
        except PermissionError:
            break
        except _ERRORS:
            continue  # Only the named read can be tried again.
    with _lock:
        if _receipts.get(key) is not receipt:
            return
        del _receipts[key]
    _failure(watch, reason, task=f"{ns}/{name}")


def _start_watch(agent, key, receipt, env, target):
    from tools.approval import task_failure_notifier

    watch = _FollowUp(agent.profile, key, receipt, task_failure_notifier())
    threading.Thread(target=_watch, args=(watch, env, target),
                     name="certificate-follow-up", daemon=True).start()


def _failure(agent, text, *, task=None, uncertain=False):
    agent._member_notice = text
    if task:
        from agent.member_tasks import notify_failure

        notify_failure(agent, f"证书任务 {task}：{text}")
    result = {"exitCode": 1, "stdout": "", "stderr": text}
    if uncertain:
        result["success"] = False
    return result


def _run(agent, env, target, args, data=""):
    from agent.codex_environment import host_tool_env
    from agent.codex_execution import require_member_context

    if isinstance(agent, _FollowUp):
        agent.check(args, data)
    else:
        require_member_context(agent)
        if agent._closed or agent._interrupt_requested:
            raise PermissionError("Task cancelled")
    if host_tool_env() != env or _target(env) != target:
        raise PermissionError("Target changed or task cancelled")
    if data:
        agent._dispatched_write = True
    result = subprocess.run(target[0] + args, input=data, env=env, cwd="/",
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError("Cluster operation failed")
    if not result.stdout.strip() and "--ignore-not-found" in args:
        return None
    return json.loads(result.stdout)


def _cert_query(ns, name):
    return ["get", _RESOURCES["certificate"], name, "-n", ns, "-o", "json", "--ignore-not-found"]


def _read_cert(agent, env, target, ns, name):
    return _run(agent, env, target, _cert_query(ns, name))


def _identity(obj, ns, name):
    meta = obj["metadata"]
    if (obj.get("kind") != "Certificate" or obj.get("apiVersion") != "cert-manager.io/v1"
            or meta["namespace"] != ns or meta["name"] != name or not meta["uid"]
            or not meta["generation"] or meta.get("deletionTimestamp")):
        raise ValueError
    spec = json.dumps(obj["spec"], sort_keys=True).encode()
    return meta["uid"], meta["generation"], hashlib.sha256(spec).digest()


def _observe(agent, env, target, key, obj):
    """A later named check can resolve only a still-pending receipt."""
    with _lock:
        receipt = _receipts.get(key)
        if isinstance(agent, _FollowUp) and receipt is not agent.receipt:
            return
        if not receipt or receipt[0] <= time.monotonic() or not receipt[1]:
            return
    ns, name = key[-2:]
    label = f"{ns}/{name}"
    meta, status = obj["metadata"], obj.get("status", {})
    conditions = status.get("conditions", [])
    ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)
    # A generic Failed reason may be retried by cert-manager. Only an
    # explicit denial or invalid request warrants compensation.
    failure = any(c.get("type") == "Issuing" and c.get("status") == "False"
                  and c.get("observedGeneration") == meta.get("generation")
                  and c.get("reason") in ("Denied", "InvalidRequest")
                  for c in conditions)
    if not ready and not failure:
        return
    with _lock:
        if _receipts.get(key) is not receipt or receipt[0] <= time.monotonic():
            return
        del _receipts[key]
    if ready:
        return
    try:
        if (_identity(obj, ns, name) != receipt[1] or not meta.get("resourceVersion")
                or status.get("revision") or status.get("notBefore")):
            raise ValueError
    except _ERRORS:
        return _failure(agent, "签发失败，无法确认仍为本次创建且未变更的申请，未回滚。", task=label)
    # The API server checks both values atomically. Orphan dependents so that
    # compensation never cascades to an associated Secret.
    path = f"/apis/cert-manager.io/v1/namespaces/{ns}/certificates/{name}"
    options = {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Orphan",
               "preconditions": {"uid": meta["uid"], "resourceVersion": meta["resourceVersion"]}}
    try:
        _run(agent, env, target, ["delete", "--raw", path, "-f", "-"], json.dumps(options))
        if _read_cert(agent, env, target, ns, name) is None:
            return _failure(agent, "签发失败，已撤销本次创建的证书申请，未删除 Secret。", task=label)
    except _ERRORS:
        pass
    return _failure(agent, "签发失败，未能确认申请是否撤销，请核查资源状态。", task=label, uncertain=True)


def _result(obj):
    items = obj["items"] if obj.get("kind") == "List" else [obj]
    data = {"items": [_summary(item) for item in items[:100]], "total": len(items)}
    return {"exitCode": 0, "stdout": json.dumps(data), "stderr": ""}


def _create(agent, env, target, args, manifest, key):
    from agent.codex_execution import approve_operation

    ns, name = key[-2:]
    label = f"{ns}/{name}"
    existing = _read_cert(agent, env, target, ns, name)
    if existing:
        failure = _observe(agent, env, target, key, existing)
        return failure or dict(_result(existing), alreadyExists=True)
    with _lock:
        if key in _receipts:
            return _failure(agent, "上次提交结果尚未确认，未重复申请。", uncertain=True)
    spec = json.loads(manifest)["spec"]
    issuer = spec["issuerRef"]
    approve_operation(agent, "terminal", {
        "command": shlex.join(target[0] + args) + "\nstdin:\n" + manifest, "workdir": "/",
        "task": "申请 TLS 证书", "target": f"{target[0][4]} / {ns} / {name}",
        "purpose": (f"为 {spec['dnsNames'][0]} 启用 HTTPS，在 {ns} 新建证书 {name}，"
                    f"使用 {issuer['kind']} {issuer['name']}，可能生成或更新 Secret {spec['secretName']}。"),
        "rollback": "15 分钟内确认首次签发被拒绝或请求无效，仅撤销本次创建且未变更的申请，不删除 Secret。",
    })
    try:
        existing = _read_cert(agent, env, target, ns, name)
        if existing:
            return _failure(agent, "审批期间同名申请已存在，未创建或覆盖。", task=label)
    except _ERRORS:
        return _failure(agent, "审批后目标发生变化、请求已取消或检查失败，未创建。", task=label)
    expiry = time.monotonic() + 900
    with _lock:
        _receipts[key] = (expiry, None)
    try:
        created = _run(agent, env, target, args, manifest)
        identity = _identity(created, ns, name)
        receipt = (expiry, identity)
        with _lock:
            _receipts[key] = receipt
        for delay in (0, *_POLL_DELAYS):
            if delay:
                if agent._closed or agent._interrupt_requested:
                    raise PermissionError
                time.sleep(delay)
            current = _read_cert(agent, env, target, ns, name)
            if not current or _identity(current, ns, name) != identity:
                raise ValueError
            failure = _observe(agent, env, target, key, current)
            if failure:
                return failure
            if _summary(current).get("Ready") == "True":
                return _result(current)
        _start_watch(agent, key, receipt, env, target)
        return dict(_result(current), pending=True)
    except (*_ERRORS, RuntimeError):
        with _lock:
            _receipts[key] = (expiry, None)
        return _failure(agent, "未能确认提交或签发结果，未自动撤销，请先查询状态，避免重复申请。",
                        task=label, uncertain=True)


def execute_kubectl(agent, command):
    from agent.codex_environment import host_tool_env
    from agent.codex_execution import require_member_context
    from agent.member_tasks import task_scope

    try:
        if agent._shared_member is not True or agent.environment.unrestricted_execution:
            raise ValueError
        args, manifest = _plan(command)
    except ValueError:
        agent._member_notice = "请每次只提交一项集群查询或证书申请，指定命名空间。不能读取 Secret 内容。"
        raise PermissionError(agent._member_notice) from None

    require_member_context(agent)
    env = host_tool_env()
    try:
        target = _target(env)
    except _ERRORS:
        agent._member_notice = "主机缺少可用的 kubectl 或集群配置，这次操作未执行。"
        raise PermissionError(agent._member_notice) from None

    with _lock:
        for key, receipt in list(_receipts.items()):
            if receipt[0] <= time.monotonic() and receipt[1] is None:
                del _receipts[key]
    try:
        if manifest:
            meta = json.loads(manifest)["metadata"]
            key = (task_scope(agent), target[2], meta["namespace"], meta["name"])
            with _lock:
                if key in _creating:
                    return _failure(agent, "同名申请正在处理，未重复提交。")
                _creating.add(key)
            try:
                return _create(agent, env, target, args, manifest, key)
            finally:
                with _lock:
                    _creating.discard(key)
        obj = _run(agent, env, target, args)
        if args[1] == _RESOURCES["certificate"] and len(args) == 7:
            key = (task_scope(agent), target[2], args[4], args[2])
            failure = _observe(agent, env, target, key, obj)
            if failure:
                return failure
        return _result(obj)
    except PermissionError:
        raise
    except _ERRORS:
        return _failure(agent, "集群查询未成功，请检查集群连接、资源名称和访问权限。")
