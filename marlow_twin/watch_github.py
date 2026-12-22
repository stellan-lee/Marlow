"""Optional GitHub PR observer. Webhooks invalidate; only fresh gh data is trusted."""

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import re
import time

from .config import _private, load
from .watch import delivery_options, route, snapshot, submit, validate


def config(settings):
    path = settings.home / "watch-github.json"
    _private(path)
    rules = snapshot(path.read_bytes())
    if not isinstance(rules, dict) or not 1 <= len(rules) <= 30:
        raise ValueError("expected 1..30 watched PRs")
    for key, rule in rules.items():
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*", key)
            or not isinstance(rule, dict)
            or set(rule) - {"goal", "window", "lead", "due", "review", "action"}
            or not isinstance(rule.get("goal"), str)
            or not 1 <= len(rule["goal"]) <= 80
        ):
            raise ValueError("invalid GitHub watch rule")
        project(
            key,
            rule,
            {
                "state": "OPEN",
                "isDraft": False,
                "mergedAt": None,
                "reviewDecision": "",
                "mergeable": "UNKNOWN",
            },
            100,
        )
    return rules


def project(key, rule, pr, now):
    if (
        pr["state"] not in ("OPEN", "CLOSED", "MERGED")
        or type(pr["isDraft"]) is not bool
    ):
        raise ValueError("unknown PR state")
    if pr["state"] == "MERGED" and pr["mergedAt"]:
        state, summary = "passed", "代码已合并。发布、现场验证和客户验收另行核对。"
    elif pr["state"] == "CLOSED":
        state, summary = "changed", "PR 已关闭，未合并。请核实是否有替代路径。"
    elif pr["isDraft"]:
        state, summary = "waiting", "PR 仍为草稿。"
    elif pr.get("mergeable") == "CONFLICTING":
        state, summary = "failed", "本 PR 存在合并冲突。"
    elif pr.get("reviewDecision") == "CHANGES_REQUESTED":
        state, summary = "missing", "评审要求修改，尚未合并。"
    else:
        state, summary = "waiting", "仍未合并。"
    result = {k: v for k, v in rule.items() if k != "goal"}
    result.update(
        item="gh:" + key,
        rev=time.time_ns(),
        observed=now,
        state=state,
        evidence=key,
        summary=rule["goal"] + " · " + summary,
        until=now + 7 * 86400,
    )
    validate(result)
    return result


async def read_pr(key):
    repo, num = key.split("#")
    proc = await asyncio.create_subprocess_exec(
        "gh",
        "pr",
        "view",
        num,
        "--repo",
        "github.com/" + repo,
        "--json",
        "state,isDraft,mergedAt,mergeable,reviewDecision",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={**os.environ, "GH_PROMPT_DISABLED": "1"},
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 30)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise RuntimeError("gh query failed")
    return snapshot(out)


def authenticate(body, signature, secret):
    if not secret or len(secret) < 32:
        raise ValueError("use at least 32 bytes for webhook secret")
    expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    return signature.isascii() and hmac.compare_digest(expected, signature)


async def refresh(settings, rules, key, live):
    pr = await read_pr(key)
    if not settings.current() or config(settings) != rules:
        raise PermissionError("watch configuration changed")
    await submit(settings, live, [project(key, rules[key], pr, int(time.time()))])


async def serve(settings, live, port):
    from aiohttp import web

    secret = os.environ["MARLOW_WATCH_SECRET"].encode()
    authenticate(b"", "", secret)
    rules = config(settings)
    locks = {key: asyncio.Lock() for key in rules}

    async def update(key):
        async with locks[key]:
            await refresh(settings, rules, key, live)

    async def receive(request):
        body = await request.read()
        if not authenticate(
            body, request.headers.get("X-Hub-Signature-256", ""), secret
        ):
            raise web.HTTPForbidden()
        msg = json.loads(body)
        if isinstance(msg, dict) and isinstance(msg.get("pull_request"), dict):
            key = (
                str(msg["repository"]["full_name"])
                + "#"
                + str(msg["pull_request"]["number"])
            )
            if key in rules:
                await update(key)
        return web.Response(status=204)

    app = web.Application(client_max_size=2**20)
    app.router.add_post("/watch/github", receive)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", port).start()
        for key in rules:
            await update(key)
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    delivery_options(parser)
    parser.add_argument("--port", type=int, default=8971)
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_args()
    settings = load()
    if args.live:
        route(settings)
    asyncio.run(serve(settings, args.live, args.port))
